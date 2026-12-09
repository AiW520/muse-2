"""Recovery uses authorized existing VMs; acknowledgement never implies readiness."""
import asyncio
import pytest
from app.muse_engine import protocol_client as pc
from app.upstream_errors import UpstreamHTTPError


def session(state='STOPPED', **changes):
    return dict(status='assigned', vm_id='private-vm', vm_state=state,
                endpoint_url='private-endpoint', vm_type='hatch_vm', **changes)


def run_probe(monkeypatch, replies, *, allow=True, wait=0.1):
    client = pc.HatchProtocolClient({'hatch_sess': 'private-cookie'})
    calls = []
    def http(method, url, body=None, **kwargs):
        calls.append((method, url, body))
        value = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(value, Exception): raise value
        return value
    monkeypatch.setattr(client, '_http', http)
    async def run():
        try:
            return await client._ready_workspace(allow, wait_sec=wait, poll_sec=0.001)
        finally:
            await client.close()
    return client, calls, run


def test_wakes_once_waits_for_running_and_updates_public_state(monkeypatch):
    client, calls, run = run_probe(monkeypatch, [session(), {'ok': True}, session('STARTING'), session('RUNNING')])
    assert asyncio.run(run())['vm_state'] == 'RUNNING'
    assert [m for m, _, _ in calls] == ['GET', 'POST', 'GET', 'GET']
    assert calls[1][2]['vm_id'] == 'private-vm'
    assert client.workspace['vm_state'] == 'RUNNING' and client.wake_requested
    assert 'private-' not in str(client.workspace)


def test_running_workspace_never_wakes(monkeypatch):
    _, calls, run = run_probe(monkeypatch, [session('RUNNING')])
    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize('value,code', [({'status':'unassigned'}, 'workspace_unassigned'),
    (session('DISABLED'), 'workspace_disabled'), (session('DELETED'), 'workspace_disabled')])
def test_never_wakes_missing_or_disabled_workspace(monkeypatch, value, code):
    _, calls, run = run_probe(monkeypatch, [value])
    with pytest.raises(pc.WorkspaceNotReady) as error: asyncio.run(run())
    assert error.value.code == code and len(calls) == 1


def test_acknowledgement_and_stopped_never_count_as_success(monkeypatch):
    client, calls, run = run_probe(monkeypatch, [session(), {'ok':True}, session()], wait=0.01)
    with pytest.raises(pc.WorkspaceNotReady) as error: asyncio.run(run())
    assert error.value.code == 'workspace_wait_timeout'
    assert sum(m == 'POST' for m, _, _ in calls) == 1
    assert client.workspace['vm_state'] == 'STOPPED'


@pytest.mark.parametrize('phase', ['wake', 'poll'])
@pytest.mark.parametrize('status', [401,403,429,503])
def test_upstream_error_stops_without_retry_or_account_rotation(monkeypatch, phase, status):
    error = UpstreamHTTPError(status, 120 if status == 429 else None)
    replies = [session(), error] if phase == 'wake' else [session(), {}, error]
    _, calls, run = run_probe(monkeypatch, replies)
    with pytest.raises(UpstreamHTTPError) as caught: asyncio.run(run())
    assert caught.value is error
    assert len(calls) == (2 if phase == 'wake' else 3)
    assert sum(m == 'POST' for m, _, _ in calls) == 1


def test_changed_workspace_not_used(monkeypatch):
    changed=session('RUNNING'); changed['vm_id']='different'
    _, calls, run = run_probe(monkeypatch, [session(), {}, changed])
    with pytest.raises(pc.WorkspaceNotReady) as error: asyncio.run(run())
    assert error.value.code == 'workspace_changed' and len(calls) == 3


def test_confidential_workspace_not_woken(monkeypatch):
    value=session();value['vm_type']='confidential_vm'
    _, calls, run=run_probe(monkeypatch, [value])
    with pytest.raises(pc.MuseGenerationError, match='confidential'): asyncio.run(run())
    assert len(calls) == 1


def test_polling_can_be_cancelled_without_additional_wake(monkeypatch):
    client, calls, run=run_probe(monkeypatch, [session(), {}, session()], wait=60)
    async def cancel():
        task=asyncio.create_task(run())
        while len(calls) < 3: await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
    asyncio.run(cancel())
    assert sum(m == 'POST' for m, _, _ in calls) == 1


def test_budget_deadline_never_shrinks_transport_timeout_or_marks_proxy_failed(monkeypatch):
    import time
    client=pc.HatchProtocolClient({'hatch_sess':'private'},proxy={'server':'http://localhost:7900'})
    calls=[]
    def http(method,url,body=None,**kwargs):
        calls.append(method)
        if len(calls)==1: return session()
        if method=='POST': return {}
        assert kwargs['request_timeout']==10
        time.sleep(0.02)
        raise pc.BootstrapTimeout('safe timeout')
    monkeypatch.setattr(client,'_http',http)
    async def run():
        try:
            with pytest.raises(pc.WorkspaceNotReady) as error:
                await client._ready_workspace(True,wait_sec=0.01,poll_sec=0.001)
            assert error.value.code=='workspace_wait_timeout'
        finally: await client.close()
    asyncio.run(run())
    assert calls==['GET','POST','GET']


def test_http_timeout_does_not_implicate_proxy(monkeypatch):
    import requests
    client=pc.HatchProtocolClient({'hatch_sess':'private'},proxy={'server':'http://localhost:7900'})
    def request(*args,**kwargs): raise requests.ReadTimeout('private-cookie')
    monkeypatch.setattr(client._http_session,'request',request)
    try:
        with pytest.raises(pc.BootstrapTimeout) as error:
            client._http('GET','https://muse.ai/api/session')
        assert 'private' not in str(error.value)
    finally: asyncio.run(client.close())


def test_unknown_with_endpoint_can_probe_protocol_without_wake(monkeypatch):
    client,calls,run=run_probe(monkeypatch,[session('UNKNOWN')],allow=False)
    result=asyncio.run(run())
    assert result['vm_state']=='UNKNOWN'
    assert client.workspace['vm_state']=='UNKNOWN'
    assert not client.wake_requested and [m for m,_,_ in calls]==['GET']


def test_unknown_without_endpoint_still_requires_workspace_recovery(monkeypatch):
    value=session('UNKNOWN');value['endpoint_url']=None
    _,calls,run=run_probe(monkeypatch,[value],allow=False)
    with pytest.raises(pc.WorkspaceNotReady) as error:asyncio.run(run())
    assert error.value.code=='workspace_not_ready' and len(calls)==1
