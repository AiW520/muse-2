"""Bounded, single-process generation dispatch and exclusive account leases.

Queued work does not create a thread. Only running jobs do. A lease is held
until upstream work actually exits, including after an HTTP client disconnects.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from app.redis_limits import Lease


class SchedulingError(RuntimeError):
    code = "scheduler_error"


class QueueFull(SchedulingError):
    code = "queue_full"


class QueueTimeout(SchedulingError):
    code = "queue_timeout"


class NoAvailableAccounts(SchedulingError):
    code = "empty_pool"


class LeaseUnavailable(SchedulingError):
    code = 'coordination_unavailable'
    status_code = 503


@dataclass
class Job:
    work: Callable[[], Any]
    future: Future
    deadline: float
    principal: str = 'admin-console'
    model: str = 'unknown'
    principal_limit: int = 500
    model_limit: int = 500


class GenerationScheduler:
    def __init__(self, limit: int = 2, queue_capacity: int = 64, coordinator=None):
        self._cv = threading.Condition(threading.RLock())
        self._limit = max(1, limit)
        self._capacity = max(0, queue_capacity)
        self._pending: deque[Job] = deque()
        self._running = 0
        self._busy: set[str] = set()
        self._closed = False
        self._local = threading.local()
        self._dispatcher: threading.Thread | None = None
        self.coordinator = coordinator
        self._principals: dict[str, int] = {}
        self._models: dict[str, int] = {}
        self._account_leases: dict[str, Lease] = {}
        self._lease_lost = False

    def configure(self, limit: int, queue_capacity: int) -> None:
        with self._cv:
            self._limit = max(1, limit)
            self._capacity = max(0, queue_capacity)
            self._cv.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._cv:
            return {
                "running": self._running,
                "queued": sum(not j.future.cancelled() for j in self._pending),
                "busy_accounts": len(self._busy),
                "concurrency": self._limit,
                "queue_capacity": self._capacity,
                "accepting": not self._closed,
                "scope": "single_process",
                'coordination': 'redis' if self.coordinator else 'local',
                'lease_lost': self._lease_lost,
                'active_principals': len(self._principals),
                'models_running': dict(self._models),
            }

    def submit(self, work: Callable[[], Any], *, wait_sec: float, principal='admin-console', model='unknown', principal_limit=500, model_limit=500) -> Future:
        future: Future = Future()
        job = Job(work, future, time.monotonic() + max(0, wait_sec),principal,model,max(1,principal_limit),max(1,model_limit))
        with self._cv:
            if self._closed:
                if self._lease_lost: raise LeaseUnavailable('协调租约丢失，已停止接收新任务；请检查服务后重启')
                raise QueueFull("Generation scheduler is shutting down")
            self._pending = deque(j for j in self._pending if not j.future.cancelled())
            if not self._pending and self._can_start(job):
                self._start(job)
            else:
                if wait_sec <= 0 or len(self._pending) >= self._capacity:
                    raise QueueFull("Generation queue is full; retry later")
                self._pending.append(job)
                if self._dispatcher is None:
                    self._dispatcher = threading.Thread(
                        target=self._dispatch, name="muse-dispatch", daemon=True
                    )
                    self._dispatcher.start()
                self._cv.notify_all()
        return future

    def _can_start(self, job):
        return (self._running < self._limit and self._principals.get(job.principal,0) < job.principal_limit
                and self._models.get(job.model,0) < job.model_limit)

    def _lost_lease(self):
        with self._cv: self._lease_lost = True
        self.close()

    def _start(self, job: Job) -> None:
        if not job.future.set_running_or_notify_cancel():
            return
        self._running += 1
        self._principals[job.principal] = self._principals.get(job.principal,0)+1
        self._models[job.model] = self._models.get(job.model,0)+1
        try:
            threading.Thread(
                target=self._run, args=(job,), name="muse-generation", daemon=True
            ).start()
        except BaseException as exc:
            self._finish_counts(job)
            job.future.set_exception(exc)

    def _finish_counts(self, job):
        self._running -= 1
        for counts,key in ((self._principals,job.principal),(self._models,job.model)):
            counts[key] -= 1
            if not counts[key]: del counts[key]

    def _run(self, job: Job) -> None:
        self._local.deadline = job.deadline
        lease = None
        try:
            if self.coordinator:
                from app.redis_limits import CoordinationUnavailable
                while True:
                    if self._closed: raise LeaseUnavailable('调度器已停止接收任务')
                    try:
                        lease = self.coordinator.acquire([('global',self._limit),('key:'+job.principal,job.principal_limit),('model:'+job.model,job.model_limit)])
                    except CoordinationUnavailable as exc:
                        self._lost_lease()
                        raise LeaseUnavailable(str(exc)) from None
                    if lease:
                        lease.start(self._lost_lease)
                        break
                    remaining = job.deadline-time.monotonic()
                    if remaining <= 0: raise QueueTimeout('等待共享并发额度超时')
                    with self._cv: self._cv.wait(timeout=min(remaining,0.05))
            result = job.work()
            if self._lease_lost or (lease and lease.lost.is_set()):
                raise LeaseUnavailable('执行期间租约丢失，上游结果需人工核实；未自动重试')
        except BaseException as exc:
            job.future.set_exception(exc)
        else:
            job.future.set_result(result)
        finally:
            if lease: lease.release()
            with self._cv:
                self._finish_counts(job)
                self._cv.notify_all()

    def _dispatch(self) -> None:
        while True:
            expired: list[Job] = []
            with self._cv:
                if self._closed:
                    return
                now = time.monotonic()
                remaining: deque[Job] = deque()
                for job in self._pending:
                    if job.future.cancelled():
                        continue
                    if now >= job.deadline:
                        expired.append(job)
                    else:
                        remaining.append(job)
                self._pending = remaining
                pending: deque[Job] = deque()
                while self._pending:
                    job = self._pending.popleft()
                    if self._can_start(job): self._start(job)
                    else: pending.append(job)
                self._pending = pending
                if not expired:
                    self._cv.wait(timeout=0.1)
            for job in expired:
                if job.future.set_running_or_notify_cancel():
                    job.future.set_exception(QueueTimeout("Generation queue wait timed out"))

    def acquire_account(
        self,
        pick: Callable[[set[str]], dict[str, Any] | None],
        *,
        wait_sec: float,
        cancelled: threading.Event | None = None,
        can_wait: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        deadline = min(
            getattr(self._local, "deadline", float("inf")),
            time.monotonic() + max(0, wait_sec),
        )
        first_attempt = True
        with self._cv:
            while True:
                if self._closed or (cancelled is not None and cancelled.is_set()):
                    raise QueueTimeout("Generation cancelled while waiting for an account")
                if not first_attempt and time.monotonic() >= deadline:
                    raise QueueTimeout("Timed out waiting for a free account")
                first_attempt = False
                # Selection and reservation are atomic across every generation kind.
                excluded = set(self._busy)
                shared_busy = False
                while (account := pick(excluded)) is not None:
                    aid = str(account["id"])
                    if aid in excluded:
                        raise RuntimeError("Account picker returned an occupied account")
                    granted = True
                    if self.coordinator:
                        from app.redis_limits import CoordinationUnavailable
                        try: lease = self.coordinator.acquire([('account:'+aid,1)])
                        except CoordinationUnavailable as exc:
                            self._lost_lease(); raise LeaseUnavailable(str(exc)) from None
                        granted = lease is not None
                        if lease:
                            self._account_leases[aid] = lease
                            lease.start(self._lost_lease)
                    if granted:
                        self._busy.add(aid)
                        return account
                    shared_busy = True
                    excluded.add(aid)
                if not shared_busy and not self._busy and not (can_wait and can_wait()):
                    raise NoAvailableAccounts("No eligible account is available")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QueueTimeout("Timed out waiting for a free account")
                self._cv.wait(timeout=min(remaining, 0.1))

    @contextmanager
    def maintenance(self, account_ids):
        """Reject mutations of in-flight accounts; share the generation lease."""
        ids = set(account_ids)
        lease = None
        with self._cv:
            if self._closed:
                raise QueueFull('调度器正在关闭')
            if ids & self._busy:
                raise QueueFull("账号正在执行任务，请完成后修改或检测")
            if self.coordinator and ids:
                from app.redis_limits import CoordinationUnavailable
                try: lease = self.coordinator.acquire([('account:'+aid,1) for aid in sorted(ids)])
                except CoordinationUnavailable as exc:
                    self._lost_lease(); raise LeaseUnavailable(str(exc)) from None
                if lease is None: raise QueueFull('账号正在其他执行进程中使用，拒绝修改或检测')
                lease.start(self._lost_lease)
            self._busy.update(ids)
        try:
            yield
        finally:
            if lease: lease.release()
            with self._cv:
                self._busy.difference_update(ids)
                self._cv.notify_all()

    def account_active(self, account_id: str) -> bool:
        with self._cv:
            return account_id in self._busy

    def release_account(self, account_id: str) -> None:
        with self._cv:
            lease = self._account_leases.pop(str(account_id),None)
            self._busy.discard(str(account_id))
            self._cv.notify_all()
        if lease: lease.release()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            pending = list(self._pending)
            self._pending.clear()
            self._cv.notify_all()
        for job in pending:
            job.future.cancel()

    def wait_idle(self, timeout: float) -> bool:
        """Wait for real upstream work/maintenance, without releasing live leases."""
        deadline = time.monotonic() + max(0, timeout)
        with self._cv:
            while self._running or self._busy:
                remaining = deadline-time.monotonic()
                if remaining <= 0: return False
                self._cv.wait(timeout=remaining)
            return True


scheduler = GenerationScheduler()
