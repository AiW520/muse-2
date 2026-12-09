import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.muse_engine.scheduler import GenerationScheduler, QueueFull, QueueTimeout


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.005)


def test_100_accounts_run_in_parallel_without_account_overlap():
    scheduler = GenerationScheduler(limit=100, queue_capacity=100)
    accounts = [{"id": str(i)} for i in range(100)]
    barrier = threading.Barrier(100)
    seen = set()
    lock = threading.Lock()

    def work():
        account = scheduler.acquire_account(
            lambda busy: next((a for a in accounts if a["id"] not in busy), None),
            wait_sec=5,
        )
        try:
            with lock:
                assert account["id"] not in seen
                seen.add(account["id"])
            barrier.wait(timeout=5)
            return account["id"]
        finally:
            scheduler.release_account(account["id"])

    try:
        futures = [scheduler.submit(work, wait_sec=5) for _ in accounts]
        assert len({f.result(timeout=8) for f in futures}) == 100
        wait_for(lambda: scheduler.snapshot()["running"] == 0)
        assert scheduler.snapshot()["busy_accounts"] == 0
    finally:
        scheduler.close()


def test_single_account_serializes_jobs_and_releases_after_exception():
    scheduler = GenerationScheduler(limit=8, queue_capacity=100)
    occupied = 0
    completed = 0
    guard = threading.Lock()

    def work(i):
        nonlocal occupied, completed
        account = scheduler.acquire_account(
            lambda busy: None if "one" in busy else {"id": "one"}, wait_sec=5
        )
        try:
            with guard:
                occupied += 1
                assert occupied == 1
            time.sleep(0.002)
            if i == 9:
                raise ValueError("upstream failed")
            completed += 1
        finally:
            with guard:
                occupied -= 1
            scheduler.release_account(account["id"])

    try:
        futures = [scheduler.submit(lambda i=i: work(i), wait_sec=5) for i in range(50)]
        for i, f in enumerate(futures):
            if i == 9:
                with pytest.raises(ValueError):
                    f.result(timeout=8)
            else:
                f.result(timeout=8)
        assert completed == 49
        assert scheduler.snapshot()["busy_accounts"] == 0
    finally:
        scheduler.close()


def test_queue_is_bounded_and_cancelled_job_never_runs():
    scheduler = GenerationScheduler(limit=1, queue_capacity=1)
    release = threading.Event()
    invoked = []
    try:
        active = scheduler.submit(lambda: release.wait(3), wait_sec=3)
        queued = scheduler.submit(lambda: invoked.append("cancelled"), wait_sec=3)
        with pytest.raises(QueueFull):
            scheduler.submit(lambda: None, wait_sec=3)
        assert queued.cancel()
        replacement = scheduler.submit(lambda: invoked.append("replacement"), wait_sec=3)
        release.set()
        active.result(timeout=3)
        replacement.result(timeout=3)
        assert invoked == ["replacement"]
    finally:
        release.set()
        scheduler.close()


def test_waiting_job_expires_even_while_all_workers_are_blocked():
    scheduler = GenerationScheduler(limit=1, queue_capacity=1)
    release = threading.Event()
    try:
        active = scheduler.submit(lambda: release.wait(3), wait_sec=3)
        queued = scheduler.submit(lambda: pytest.fail("expired job executed"), wait_sec=0.02)
        with pytest.raises(QueueTimeout):
            queued.result(timeout=1)
        assert not active.done()
    finally:
        release.set()
        active.result(timeout=3)
        scheduler.close()


def test_atomic_admission_under_simultaneous_requests():
    scheduler = GenerationScheduler(limit=2, queue_capacity=3)
    release = threading.Event()
    accepted = []

    def submit():
        try:
            return scheduler.submit(lambda: release.wait(3), wait_sec=3)
        except QueueFull:
            return None

    try:
        with ThreadPoolExecutor(max_workers=20) as callers:
            accepted = [f for f in callers.map(lambda _: submit(), range(20)) if f]
        assert len(accepted) == 5
        assert scheduler.snapshot()["running"] == 2
        assert scheduler.snapshot()["queued"] == 3
    finally:
        release.set()
        for f in accepted:
            f.result(timeout=3)
        scheduler.close()


def test_lowering_concurrency_does_not_replace_live_locks():
    scheduler = GenerationScheduler(limit=2, queue_capacity=3)
    release = threading.Event()
    ran = threading.Event()
    try:
        active = [scheduler.submit(lambda: release.wait(3), wait_sec=3) for _ in range(2)]
        scheduler.configure(1, 3)
        queued = scheduler.submit(ran.set, wait_sec=3)
        assert not ran.wait(0.05)
        release.set()
        for f in active:
            f.result(timeout=3)
        queued.result(timeout=3)
    finally:
        release.set()
        scheduler.close()


def test_key_and_model_limits_do_not_block_other_eligible_jobs():
    scheduler = GenerationScheduler(limit=4, queue_capacity=4)
    release = threading.Event()
    blocked_calls = []
    try:
        active = scheduler.submit(lambda: release.wait(3), wait_sec=3,
                                  principal='a', model='image', principal_limit=1, model_limit=1)
        same_key = scheduler.submit(lambda: blocked_calls.append('key'), wait_sec=3,
                                    principal='a', model='chat', principal_limit=1, model_limit=1)
        same_model = scheduler.submit(lambda: blocked_calls.append('model'), wait_sec=3,
                                      principal='b', model='image', principal_limit=1, model_limit=1)
        other = scheduler.submit(lambda: 'eligible', wait_sec=3,
                                 principal='b', model='chat', principal_limit=1, model_limit=1)
        assert other.result(timeout=1) == 'eligible'
        assert not blocked_calls
        assert same_key.cancel()
        release.set()
        active.result(timeout=2); same_model.result(timeout=2)
        wait_for(lambda: scheduler.snapshot()['running'] == 0)
        assert blocked_calls == ['model']
        assert scheduler.snapshot()['models_running'] == {}
        assert scheduler.snapshot()['active_principals'] == 0
    finally: release.set(); scheduler.close()


def test_shutdown_waits_for_live_upstream_and_cancels_only_queued_jobs():
    scheduler = GenerationScheduler(limit=1)
    release = threading.Event()
    try:
        running = scheduler.submit(lambda: release.wait(3), wait_sec=3)
        queued = scheduler.submit(lambda: pytest.fail('shutdown ran queued work'), wait_sec=3)
        scheduler.close()
        assert queued.cancelled()
        assert not scheduler.wait_idle(0.02)
        assert not running.done()
        release.set()
        assert scheduler.wait_idle(2)
        assert running.result(timeout=1)
    finally: release.set(); scheduler.close()
