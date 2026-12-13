"""Replayed subscribe media must never become the current request's result."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.muse_engine import protocol_engine as pe
from app.muse_engine.protocol_pool import AccountNoiseWorker, TaskListener
from app.muse_engine.engine import MuseGenerationError


def event(name, device, **payload):
    return {'event': name, 'payload': {'chat_context': {'device_id': device}, **payload}}


def presentation(device, path='current.png'):
    return event('delta.presentation', device, data={'images': [
        {'path': 'sandbox://workspace/imagine_media/' + path, 'mime': 'image/png'}]})


def completion(device, **extra):
    return event('delta.message_done', device, status='completed', **extra)


def exercise(monkeypatch, batches):
    """Run the real stream consumer with serialized, offline upstream events."""
    clients = []
    class Client:
        node_id = 'current-task'
        def __init__(self, *args, **kwargs):
            self.timings = {}
            self.responses = {1: SimpleNamespace(body=bytearray())}
            self.downloads = []
            self.closed = False
            self.clock = 0
            self.batches = iter(batches)
            clients.append(self)
        def _mark(self, name): self.timings[name] = self.clock
        async def connect(self): pass
        async def subscribe(self): return 1, {'payload': {}}
        def advance(self):
            self.clock += 20
            values = next(self.batches, [])
            self.responses[1].body.extend(b''.join(json.dumps(e).encode() + b'\n' for e in values))
        async def request(self, *args):
            self.advance()
            return SimpleNamespace(status=200, json=lambda: {'message_id': 'new-message'})
        async def wait_update(self, *args): self.advance()
        async def download_bytes(self, resource):
            self.downloads.append(resource['path'])
            return b'current-result'
        async def close(self): self.closed = True
    monkeypatch.setattr(pe, 'HatchProtocolClient', Client)
    # Patch only this module's clock; never change asyncio's clock globally.
    monkeypatch.setattr(pe, 'time', SimpleNamespace(monotonic=lambda: clients[0].clock if clients else 0, perf_counter=lambda: 0))
    engine = pe.ProtocolEngine(SimpleNamespace())
    async def collect():
        return [value async for value in engine._stream({}, 'offline', expect='image', timeout=120,
            reference_images=None, proxy=None, use_pool=False)]
    return collect, clients


def test_history_foreign_and_unscoped_results_do_not_win(monkeypatch):
    collect, clients = exercise(monkeypatch, [
        [presentation('historical-task', 'old.png'), completion('historical-task'),
         presentation(None, 'unscoped.png'), completion(None)],
        [presentation('current-task'), completion('current-task')],
    ])
    result = asyncio.run(collect())
    assert result[-1]['resource']['path'].endswith('/current.png')
    assert clients[0].downloads == ['sandbox://workspace/imagine_media/current.png']
    assert clients[0].closed


def test_own_presentation_waits_for_own_completion(monkeypatch):
    collect, clients = exercise(monkeypatch, [
        [presentation('current-task')],
        [completion('foreign-task')],
        [event('delta.message_done', 'current-task', status='failed')],
    ])
    with pytest.raises(MuseGenerationError, match='failed'):
        asyncio.run(collect())
    assert clients[0].downloads == [] and clients[0].closed


def test_history_without_current_result_fails_instead_of_false_success(monkeypatch):
    collect, clients = exercise(monkeypatch, [
        [presentation('foreign-task', 'old.png'), completion('foreign-task')],
        [completion('current-task', transcript={'messages': [presentation('foreign-task', 'transcript.png')]})],
    ])
    with pytest.raises(MuseGenerationError, match='未提供可确认属于本次请求'):
        asyncio.run(collect())
    assert clients[0].downloads == [] and clients[0].closed


def test_placeholders_and_tool_input_are_not_finished_outputs(monkeypatch):
    asset = {'path': 'sandbox://workspace/imagine_media/input.png', 'mime': 'image/png'}
    collect, clients = exercise(monkeypatch, [[
        event('delta.placeholder', 'current-task', data=asset),
        event('delta.tool_done', 'current-task', input=asset),
        completion('current-task'),
    ]])
    with pytest.raises(MuseGenerationError, match='未提供可确认属于本次请求'):
        asyncio.run(collect())
    assert clients[0].downloads == []


def test_explicit_current_completion_resources_are_supported(monkeypatch):
    asset = {'path': 'sandbox://workspace/imagine_media/current.png', 'mime': 'image/png'}
    collect, clients = exercise(monkeypatch, [[completion('current-task', resources=[asset])]])
    result = asyncio.run(collect())
    assert result[-1]['data'] == b'current-result'
    assert clients[0].downloads == [asset['path']]


def test_pool_does_not_broadcast_foreign_or_missing_device_events():
    async def run():
        # Exercise the real dispatcher without starting a second event-loop thread.
        worker = object.__new__(AccountNoiseWorker)
        a = TaskListener('a', asyncio.Queue())
        b = TaskListener('b', asyncio.Queue())
        worker.listeners = {'a': a, 'b': b}
        worker.subscription_id = 1
        worker._scan_offset = 0
        values = [presentation('historical-task'), presentation(None), presentation(['malformed']),
                  presentation('a'), completion('b')]
        raw = b''.join(json.dumps(e).encode() + b'\n' for e in values)
        async def end(*args): raise asyncio.CancelledError
        worker.client = SimpleNamespace(responses={1: SimpleNamespace(body=raw)}, wait_update=end)
        with pytest.raises(asyncio.CancelledError): await worker._dispatch_loop()
        assert a.queue.qsize() == 1 and b.queue.qsize() == 1
        assert a.queue.get_nowait()['payload']['chat_context']['device_id'] == 'a'
        assert b.queue.get_nowait()['payload']['chat_context']['device_id'] == 'b'
    asyncio.run(run())


def test_reconnect_cancels_old_dispatcher_before_starting_new_reader(monkeypatch):
    from app.muse_engine import protocol_pool as pool
    made = []
    class Client:
        def __init__(self, *args, **kwargs):
            self.ws = object(); self.closing = False; self.closed = False
            self.responses = {1: SimpleNamespace(body=b'')}
            made.append(self)
        def _mark(self, name): pass
        async def connect(self): pass
        async def subscribe(self): return 1, {}
        async def wait_update(self, *args): await asyncio.sleep(3600)
        async def close(self): self.closed = True; self.closing = True; self.ws = None
    monkeypatch.setattr(pool, 'HatchProtocolClient', Client)
    worker = AccountNoiseWorker('offline-reconnect')
    async def run():
        await worker.acquire({'hatch_sess': 'before'}, None)
        await worker.release()
        old = worker._dispatch_task
        await asyncio.sleep(0)
        await worker.acquire({'hatch_sess': 'after'}, None)
        assert old.done() and old.cancelled()
        assert made[0].closed and not made[1].closed
        assert worker._dispatch_task is not old
        await worker.release()
        await worker.close_client()
        assert made[1].closed and worker._dispatch_task is None and worker._refs == 0
    try: worker.call(run(), timeout=5)
    finally: worker.shutdown()
    assert not worker.thread.is_alive()


@pytest.mark.parametrize('stage', ['connect', 'subscribe'])
def test_failed_bootstrap_closes_client_and_releases_worker_reference(monkeypatch, stage):
    from app.muse_engine import protocol_pool as pool
    made = []
    class Client:
        def __init__(self, *args, **kwargs): self.closed = False; made.append(self)
        def _mark(self, name): pass
        async def connect(self):
            if stage == 'connect': raise MuseGenerationError('offline failure')
        async def subscribe(self): raise MuseGenerationError('offline failure')
        async def close(self): self.closed = True
    monkeypatch.setattr(pool, 'HatchProtocolClient', Client)
    worker = AccountNoiseWorker('offline-failed-bootstrap')
    async def run():
        with pytest.raises(MuseGenerationError): await worker.acquire({'hatch_sess': 'test'}, None)
        assert made[0].closed and worker._refs == 0 and worker.client is None
    try: worker.call(run(), timeout=5)
    finally: worker.shutdown()


def test_connection_lost_after_admission_keeps_reservation(monkeypatch):
    from app.muse_engine.engine import GenerationOutcomeUnknown

    collect, _ = exercise(monkeypatch, [[{'type': 'pool_error'}]])
    with pytest.raises(GenerationOutcomeUnknown):
        asyncio.run(collect())


def test_missing_ack_keeps_reservation(monkeypatch):
    from app.muse_engine.engine import GenerationOutcomeUnknown

    async def lost_ack(*args):
        raise MuseGenerationError('stream reset')

    collect, _ = exercise(monkeypatch, [])
    monkeypatch.setattr(pe.HatchProtocolClient, 'request', lost_ack)
    with pytest.raises(GenerationOutcomeUnknown):
        asyncio.run(collect())


def test_media_worker_timeout_keeps_reservation(monkeypatch):
    from app.muse_engine import protocol_pool
    from app.muse_engine.engine import GenerationOutcomeUnknown

    def timeout_call(coro, timeout):
        coro.close()
        raise TimeoutError()

    monkeypatch.setattr(protocol_pool, 'get_worker', lambda aid: SimpleNamespace(call=timeout_call))
    with pytest.raises(GenerationOutcomeUnknown):
        pe.ProtocolEngine(SimpleNamespace()).generate({}, 'offline', account_id='offline')


def test_unset_ack_status_keeps_reservation(monkeypatch):
    from app.muse_engine.engine import GenerationOutcomeUnknown

    async def no_status(*args):
        return SimpleNamespace(status=None)

    collect, clients = exercise(monkeypatch, [])
    monkeypatch.setattr(pe.HatchProtocolClient, 'request', no_status)
    with pytest.raises(GenerationOutcomeUnknown):
        asyncio.run(collect())
    assert clients[0].closed
