"""Real Redis with isolated namespaces; never flush a shared database."""
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.redis_limits import Coordinator, CoordinationUnavailable
from app.muse_engine.scheduler import GenerationScheduler, LeaseUnavailable, QueueFull
from tests.test_generation_scheduler import wait_for


@pytest.fixture
def coordinator():
    url = os.environ.get('TEST_REDIS_URL')
    if not url:
        pytest.skip('Set TEST_REDIS_URL to an isolated test Redis')
    c = Coordinator(url, 'test-'+uuid.uuid4().hex, ttl_ms=600)
    c.check()
    yield c
    keys = list(c.client.scan_iter(match=c.prefix+'*'))
    if keys: c.client.delete(*keys)
    c.client.close()


def test_atomic_multiple_dimensions_without_partial_reservation(coordinator):
    first = coordinator.acquire([('global', 2), ('key:a', 1)])
    assert first
    assert coordinator.acquire([('global', 2), ('key:a', 1)]) is None
    second = coordinator.acquire([('global', 2), ('key:b', 1)])
    assert second
    assert coordinator.acquire([('global', 2)]) is None
    first.release(); second.release()
    assert not list(coordinator.client.scan_iter(match=coordinator.prefix+'*'))


def test_expired_owner_cannot_renew_or_release_replacement(coordinator):
    old = coordinator.acquire([('account', 1)])
    time.sleep(0.7)
    new = coordinator.acquire([('account', 1)])
    assert new
    assert not old.renew()
    old.release()
    assert coordinator.acquire([('account', 1)]) is None
    assert new.renew()
    new.release()


def test_heartbeat_keeps_lease_until_release(coordinator):
    lease = coordinator.acquire([('account', 1)])
    lost = threading.Event()
    lease.start(lost.set)
    try:
        time.sleep(0.9)
        assert coordinator.acquire([('account', 1)]) is None
        assert not lost.is_set()
    finally: lease.release()
    next_lease = coordinator.acquire([('account', 1)])
    assert next_lease
    next_lease.release()


def test_processes_share_one_atomic_capacity(coordinator):
    # All child processes retain their lease, so at most two may win.
    coordinator.ttl_ms = 10000
    code = '''
import os, sys
from app.redis_limits import Coordinator
c = Coordinator(os.environ['TEST_REDIS_URL'], 'unused', ttl_ms=10000)
c.prefix = sys.argv[1]
print(int(c.acquire([('global', 2), ('model', 2)]) is not None))
'''
    def attempt(_):
        result = subprocess.run([sys.executable, '-c', code, coordinator.prefix],
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, 'Redis child process failed'
        return int(result.stdout)
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(attempt, range(8))) == 2


def test_account_generation_and_maintenance_share_reservations(coordinator):
    a = GenerationScheduler(coordinator=coordinator)
    b = GenerationScheduler(coordinator=coordinator)
    pick = lambda busy: next(({'id': i} for i in ['one', 'two'] if i not in busy), None)
    try:
        with a.maintenance(['one']):
            assert b.acquire_account(pick, wait_sec=1)['id'] == 'two'
            b.release_account('two')
            with pytest.raises(QueueFull):
                with b.maintenance(['one', 'two']): pass
        assert b.acquire_account(pick, wait_sec=1)['id'] == 'one'
        b.release_account('one')
    finally: a.close(); b.close()


def test_remote_busy_account_waits_instead_of_reporting_empty(coordinator):
    a = GenerationScheduler(coordinator=coordinator)
    b = GenerationScheduler(coordinator=coordinator)
    pick = lambda busy: None if 'one' in busy else {'id': 'one'}
    a.acquire_account(pick, wait_sec=1)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            future = workers.submit(b.acquire_account, pick, wait_sec=2)
            time.sleep(0.1)
            assert not future.done()
            a.release_account('one')
            assert future.result(timeout=2)['id'] == 'one'
            b.release_account('one')
    finally: a.release_account('one'); a.close(); b.close()


def test_lost_lease_stops_admission_without_replaying_work(coordinator):
    scheduler = GenerationScheduler(coordinator=coordinator)
    started, release = threading.Event(), threading.Event()
    calls = []
    def work():
        calls.append(1); started.set(); release.wait(3)
    try:
        active = scheduler.submit(work, wait_sec=3)
        assert started.wait(2)
        keys = list(coordinator.client.scan_iter(match=coordinator.prefix+'*'))
        coordinator.client.delete(*keys)
        wait_for(lambda: scheduler.snapshot()['lease_lost'])
        assert not active.done()
        with pytest.raises(LeaseUnavailable): scheduler.submit(work, wait_sec=1)
        release.set()
        with pytest.raises(LeaseUnavailable): active.result(timeout=3)
        assert calls == [1]
        wait_for(lambda: scheduler.snapshot()['running'] == 0)
    finally: release.set(); scheduler.close()


def test_redis_connection_failure_never_falls_back_to_local():
    import socket
    # Reserve a port without listening: deterministic connection refused.
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        c = Coordinator(f'redis://127.0.0.1:{reserved.getsockname()[1]}')
        with pytest.raises(CoordinationUnavailable): c.check()
        scheduler = GenerationScheduler(coordinator=c)
        try:
            future = scheduler.submit(lambda: pytest.fail('local fallback'), wait_sec=1)
            with pytest.raises(LeaseUnavailable): future.result(timeout=3)
            assert not scheduler.snapshot()['accepting']
        finally: scheduler.close(); c.client.close()
