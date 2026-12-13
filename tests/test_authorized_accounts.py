"""Authorized account lifecycle: real SQLite/routes with an offline protocol boundary."""
import asyncio
import json
import sqlite3
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware
from app import config, proxies, account_security as security
from app.db import init_db, get_db, connect
from app.pool import store
from app.muse_engine import service, protocol_client, protocol_pool
from app.muse_engine.engine import MuseAuthError, MuseGenerationError, MuseProxyError
from app.muse_engine.scheduler import GenerationScheduler, SchedulingError
from app.routers import accounts, network, admin_auth, v1
from app.upstream_errors import UpstreamHTTPError, check_status, retry_seconds


class Probe:
    calls = []
    failure = None
    subscription_failure = None
    closed = 0
    expected_wake = False
    def __init__(self, cookies, proxy=None):
        self.cookies, self.proxy = cookies, proxy
        self.workspace = {'status': 'assigned', 'vm_state': 'RUNNING', 'vm_type': 'standard'}
    async def connect(self, *, allow_wake=True):
        assert allow_wake is self.expected_wake
        self.calls.append((dict(self.cookies), self.proxy))
        if self.failure:
            raise self.failure
    async def subscribe(self):
        if self.subscription_failure:
            raise self.subscription_failure
        return 1, None
    async def close(self):
        type(self).closed += 1


@pytest.fixture
def runtime(tmp_path, monkeypatch, database_url):
    cfg = config.Settings(_env_file=None, database_url=database_url, admin_password='test-password', acct_min_interval_sec=0)
    monkeypatch.setattr(config, '_base_settings', lru_cache(maxsize=1)(lambda: cfg))
    init_db()
    scheduler = GenerationScheduler(4, 10)
    monkeypatch.setattr(service, 'scheduler', scheduler)
    Probe.expected_wake = False
    Probe.calls, Probe.failure, Probe.subscription_failure, Probe.closed = [], None, None, 0
    monkeypatch.setattr(protocol_client, 'HatchProtocolClient', Probe)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key='test-secret')
    app.include_router(network.router, prefix='/api')
    app.include_router(accounts.router, prefix='/api')
    app.include_router(admin_auth.router)
    app.include_router(v1.router)
    @app.exception_handler(SchedulingError)
    async def busy(request, exc):
        return JSONResponse(status_code=409, content={'error':'account_busy'})
    with TestClient(app) as client:
        assert client.post('/api/login', json={'user':'admin', 'password':'test-password'}).status_code == 200
        yield client, scheduler, cfg
    scheduler.close()


def imported(client, cookie='session-test', **extra):
    r = client.post('/api/accounts/import', json={'items':[{'cookies':{'hatch_sess':cookie}, **extra}]})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize('value', [None, {}, {'hatch_sess':''}, {'hatch_sess':123}, 'hatch_sess=a\r\nX:bad', {'hatch_sess':'a;b'}, 'hatch_sess=a; hatch_sess=b'])
def test_cookie_validation(value):
    with pytest.raises(ValueError):
        security.validate_cookies(value)


def test_import_validates_protocol_encrypts_and_deduplicates(runtime):
    c, scheduler, _ = runtime
    result = imported(c, 'secret-cookie-123', label='授权账号', tags=['team'])
    aid = result['items'][0]['id']
    assert result['verified'] == 1 and Probe.closed == 1
    second = imported(c, 'secret-cookie-123')
    assert second['added'] == 0 and second['duplicate'] == 1 and len(Probe.calls) == 1
    for path in ['/api/accounts', f'/api/accounts/{aid}', '/api/accounts/export']:
        r = c.get(path)
        assert r.status_code == 200 and 'secret-cookie-123' not in r.text
        assert 'cookie_enc' not in r.text
    raw = store.get(aid)
    assert 'secret-cookie-123' not in raw['cookie_enc']
    assert store.pick_account()['id'] == aid
    assert raw['expires_at'] is None  # Never invent a successful lifetime.
    store.update(aid, password='another-sensitive-password')
    assert 'another-sensitive-password' not in c.get(f'/api/accounts/{aid}').text


@pytest.mark.parametrize('failure,state', [(MuseAuthError('secret'), 'invalid'), (MuseProxyError('secret'), 'proxy_error'), (MuseGenerationError('Unsupported confidential VM'), 'unsupported'), (MuseGenerationError('workspace not assigned'), 'workspace_required'), (UpstreamHTTPError(403), 'forbidden'), (UpstreamHTTPError(429, 123), 'rate_limited')])
def test_failed_probe_never_admits_account(runtime, failure, state):
    c, _, _ = runtime
    Probe.failure = failure
    result = imported(c)
    aid = result['items'][0]['id']
    assert result['verified'] == 0 and result['unavailable'] == 1
    assert store.get(aid)['auth_state'] == state
    assert store.pick_account() is None
    assert 'secret' not in str(result) and Probe.closed == 1


def test_subscription_failure_is_not_success(runtime):
    c, _, _ = runtime
    Probe.subscription_failure = RuntimeError('sensitive-upstream-message')
    result = imported(c)
    assert result['verified'] == 0 and Probe.closed == 1
    assert 'sensitive-upstream-message' not in str(result)


def test_pending_account_cannot_be_used_and_updates_require_validation(runtime):
    c, scheduler, _ = runtime
    aid = store.add_account(cookies={'hatch_sess':'before'})['id']
    assert store.pick_account() is None
    assert c.post(f'/api/accounts/{aid}/check').json()['ok']
    with scheduler.maintenance([aid]):
        assert c.patch(f'/api/accounts/{aid}', json={'cookie':'hatch_sess=after'}).status_code == 409
    Probe.failure = MuseAuthError('no')
    assert c.patch(f'/api/accounts/{aid}', json={'cookie':'hatch_sess=after'}).status_code == 200
    assert store.get(aid)['auth_state'] == 'invalid'
    assert store.pick_account() is None


def test_json_atomic_input_validation_and_unsupported_token(runtime):
    c, _, _ = runtime
    r = c.post('/api/accounts/import', json={'text': json.dumps([{'cookies':{'hatch_sess':'valid'}}, {'cookies':{'wrong':'bad'}}])})
    assert r.status_code == 400 and store.stats()['total'] == 0
    assert c.post('/api/accounts/import', json={'items':[{'auth_type':'token', 'token':'sensitive'}]}).status_code == 400
    assert c.post('/api/accounts/import', json={'text':'hatch_sess=a', 'replace':True}).status_code == 400


def test_proxy_binding_and_isolation(runtime, monkeypatch):
    c, scheduler, _ = runtime
    p = c.post('/api/proxies', json={'name':'出口', 'server':'https://proxy.example:8443', 'username':'user', 'password':'proxy-secret'}).json()['id']
    a = imported(c, 'account-a', proxy_id=p)['items'][0]['id']
    b = imported(c, 'account-b')['items'][0]['id']
    assert Probe.calls[0][1]['server'] == 'https://proxy.example:8443'
    assert Probe.calls[1][1] is None
    assert 'proxy-secret' not in c.get('/api/proxies').text
    with get_db() as conn:
        raw = dict(conn.execute('SELECT * FROM proxies WHERE id=?', (p,)).fetchone())
    assert 'proxy-secret' not in str(raw)
    with scheduler.maintenance([a]):
        assert c.patch(f'/api/proxies/{p}', json={'password':'new-secret'}).status_code == 409
    assert c.patch(f'/api/proxies/{p}', json={'password':'new-secret'}).status_code == 200
    assert store.get(a)['auth_state'] == 'pending' and store.get(b)['auth_state'] == 'valid'
    assert store.get_proxy(a)['password'] == 'new-secret'
    assert c.delete(f'/api/proxies/{p}').status_code == 409
    assert c.post('/api/accounts/network', json={'ids':[a], 'proxy_id':None}).status_code == 200
    assert store.get_proxy(a) is None  # Only explicit unbind permits direct.
    assert c.delete(f'/api/proxies/{p}').status_code == 200


def test_failed_shared_proxy_pauses_every_account(runtime):
    c, _, _ = runtime
    p = proxies.create('shared', {'server':'http://proxy.example:8080'})
    a = imported(c, 'a', proxy_id=p)['items'][0]['id']
    b = imported(c, 'b', proxy_id=p)['items'][0]['id']
    proxies.mark_failed(p)
    assert store.pick_account() is None
    with pytest.raises(MuseProxyError):
        store.get_proxy(a)
    assert store.get(b)['auth_state'] == 'proxy_error'


def test_groups_and_tags(runtime):
    c, _, _ = runtime
    gid = c.post('/api/account-groups', json={'name':'企业组'}).json()['id']
    aid = imported(c, group_ids=[gid], tags=['test'])['items'][0]['id']
    public = c.get(f'/api/accounts/{aid}').json()['item']
    assert public['groups'][0]['id'] == gid and public['tags'] == ['test']
    assert c.patch(f'/api/account-groups/{gid}', json={'name':'项目组'}).status_code == 200
    assert c.delete(f'/api/account-groups/{gid}').status_code == 200
    assert c.get(f'/api/accounts/{aid}').json()['item']['groups'] == []


def test_connection_identity_detects_full_cookie_and_proxy_password_changes():
    assert protocol_pool._cookie_fingerprint({'hatch_sess':'same-prefix-123A'}) != protocol_pool._cookie_fingerprint({'hatch_sess':'same-prefix-123B'})
    worker = object.__new__(protocol_pool.AccountNoiseWorker)
    assert worker._proxy_key({'server':'http://p:80','password':'a'}) != worker._proxy_key({'server':'http://p:80','password':'b'})


def test_http_429_retry_after_and_no_cross_account_retry(runtime, monkeypatch):
    c, _, _ = runtime
    a = imported(c, 'a')['items'][0]['id']; imported(c, 'b')
    calls = []
    class Engine:
        def start(self): pass
        def chat_stream(self, *args, **kwargs):
            calls.append(kwargs['account_id'])
            raise UpstreamHTTPError(429, 120)
            yield
    monkeypatch.setattr(service, 'get_engine', lambda: Engine())
    monkeypatch.setattr(service, '_renew_if_needed', lambda acc, **kw:(acc['cookies'], {}))
    r = c.post('/v1/chat/completions', json={'messages':[]}, headers={'Authorization':'Bearer mprox_offline_test'})
    assert r.status_code == 429 and r.headers['Retry-After'] == '120'
    assert len(calls) == 1
    assert store.get(calls[0])['cooldown_until'] > __import__('time').time()+100


def test_startup_rejects_weak_defaults():
    from app.security import validate_startup_security
    cfg = config.Settings(_env_file=None, admin_password='change-me')
    with pytest.raises(RuntimeError):
        validate_startup_security(cfg)


def test_replaced_credentials_do_not_inherit_previous_expiry(runtime):
    c, _, _ = runtime
    aid = store.add_account(cookies={'hatch_sess':'before'}, cookies_exp={'hatch_sess':2000000000})['id']
    assert store.get(aid)['expires_at'] == 2000000000
    r = c.patch('/api/accounts/'+aid, json={'cookie':'hatch_sess=after'})
    assert r.status_code == 200
    assert store.get(aid)['expires_at'] is None
    assert store.get_cookies(aid)[1] == {}
    bad = c.patch('/api/accounts/'+aid, json={'cookie':'hatch_sess=a; hatch_sess=b'})
    assert bad.status_code == 400
    assert store.get_cookies(aid)[0]['hatch_sess'] == 'after'


def test_protocol_quota_is_honest_and_does_not_touch_upstream(runtime, monkeypatch):
    c, _, _ = runtime
    aid = imported(c)['items'][0]['id']
    def unexpected(*a, **kw): raise AssertionError('must not touch upstream')
    monkeypatch.setattr(service, 'engine_backend', lambda:'protocol')
    monkeypatch.setattr(service.MuseEngine, 'renew_session_http', unexpected)
    r = c.post('/api/accounts/'+aid+'/quota').json()
    assert r['ok'] is False and r['found'] is False
    assert r['quota']['reason'] == 'protocol_quota_unsupported'


def test_concurrent_duplicate_imports_leave_one_identity(runtime):
    def save(_):
        try: return store.add_account(cookies={'hatch_sess':'same-concurrent'})['id']
        except store.DuplicateAccount as exc: return exc.account_id
    with ThreadPoolExecutor(max_workers=8) as workers:
        ids = list(workers.map(save, range(20)))
    assert len(set(ids)) == 1 and len(store.list_raw()) == 1


def test_network_batch_rolls_back_when_one_account_missing(runtime):
    c, _, _ = runtime
    aid = imported(c)['items'][0]['id']
    response = c.post('/api/accounts/network', json={'ids':[aid,'missing'], 'tags':['must-rollback']})
    assert response.status_code == 400
    assert store.get_public(aid)['tags'] == []


def test_legacy_migration_preserves_accounts_encrypts_proxies_and_is_repeatable(runtime):
    c, _, _ = runtime
    from app.db import is_postgres
    if is_postgres(): pytest.skip('SQLite legacy migration; PostgreSQL uses the explicit import command')
    aid = store.add_account(cookies={'hatch_sess':'old-session'})['id']
    with get_db() as conn:
        conn.execute('DELETE FROM schema_migrations WHERE version=12')
        conn.execute('UPDATE pool_accounts SET proxy_json=?,proxy_id=NULL,credential_fingerprint=NULL WHERE id=?', (json.dumps({'server':'http://old.example:80','password':'old-proxy-secret'}), aid))
    init_db(); init_db()
    row = store.get(aid)
    assert row['proxy_json'] is None and row['proxy_id']
    assert store.get_proxy(aid)['password'] == 'old-proxy-secret'
    assert store.get_cookies(aid)[0]['hatch_sess'] == 'old-session'
    with get_db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM proxies').fetchone()[0] == 1
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '16'


def test_explicit_recovery_validates_subscription_and_persists_safe_diagnostics(runtime):
    c, _, _ = runtime
    aid = store.add_account(cookies={'hatch_sess':'recover-private'})['id']
    Probe.expected_wake = True
    Probe.subscription_failure = RuntimeError('sensitive-token')
    result = c.post(f'/api/accounts/{aid}/recover').json()
    assert not result['ok'] and store.pick_account() is None
    assert result['workspace']['verification_stage'] == 'subscription'
    assert 'sensitive-token' not in str(result)
    Probe.subscription_failure = None
    result = c.post(f'/api/accounts/{aid}/recover').json()
    assert result['ok'] and store.pick_account()['id'] == aid
    assert result['workspace']['verification_stage'] == 'complete'
    assert json.loads(store.get(aid)['workspace_json'])['verification_stage'] == 'complete'
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='account.workspace_recover'").fetchone()[0] == 2


def test_recovery_obeys_account_lock_disabled_flag_cooldown_and_auth(runtime):
    c, scheduler, _ = runtime
    aid = store.add_account(cookies={'hatch_sess':'recover-private'})['id']
    with scheduler.maintenance([aid]):
        assert c.post(f'/api/accounts/{aid}/recover').status_code == 409
    store.update(aid, enabled=False)
    assert c.post(f'/api/accounts/{aid}/recover').json()['state'] == 'disabled'
    store.update(aid, enabled=True)
    Probe.expected_wake = True
    Probe.failure = UpstreamHTTPError(429, 120)
    result = c.post(f'/api/accounts/{aid}/recover').json()
    assert result['state'] == 'rate_limited'
    count = len(Probe.calls)
    assert not c.post(f'/api/accounts/{aid}/recover').json()['ok']
    assert len(Probe.calls) == count
    c.cookies.clear()
    assert c.post(f'/api/accounts/{aid}/recover').status_code == 401


def test_unknown_state_requires_real_protocol_subscription_before_admission(runtime,monkeypatch):
    c,_,_=runtime
    original=Probe.__init__
    def initialize(self,*args,**kwargs):
        original(self,*args,**kwargs)
        self.workspace['vm_state']='UNKNOWN'
    monkeypatch.setattr(Probe,'__init__',initialize)
    Probe.subscription_failure=RuntimeError('private failure')
    result=imported(c,'unknown-account')
    aid=result['items'][0]['id']
    assert result['verified']==0 and store.pick_account() is None
    Probe.subscription_failure=None
    result=c.post(f'/api/accounts/{aid}/check').json()
    assert result['ok'] and result['workspace']['vm_state']=='UNKNOWN'
    assert result['workspace']['verification_stage']=='complete'
    assert store.pick_account()['id']==aid


@pytest.mark.parametrize('entry', ['check', 'batch', 'recover', 'edit', 'cookies'])
@pytest.mark.parametrize('subscription_ok', [True, False])
def test_account_actions_revalidate_old_unknown_workspace_state(runtime, monkeypatch, entry, subscription_ok):
    """Old workspace_required rows must recover through every account action,
    but UNKNOWN must never bypass subscription or retain stale valid status.
    """
    c, _, _ = runtime
    original = Probe.__init__
    def initialize(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.workspace['vm_state'] = 'UNKNOWN'
    monkeypatch.setattr(Probe, '__init__', initialize)
    aid = store.add_account(cookies={'hatch_sess': 'unknown-existing'})['id']
    security.save_validation(aid, 'workspace_required', '历史错误：工作区未就绪',
                             {'status': 'assigned', 'vm_state': 'UNKNOWN'})
    Probe.subscription_failure = None if subscription_ok else RuntimeError('private subscription failure')
    Probe.expected_wake = entry == 'recover'
    if entry == 'batch':
        response = c.post('/api/accounts/batch', json={'ids': [aid], 'action': 'check'})
        result = response.json()['items'][0]
    elif entry == 'edit':
        response = c.patch(f'/api/accounts/{aid}', json={'cookie_header': 'hatch_sess=unknown-updated'})
        result = response.json()['verification']
    elif entry == 'cookies':
        response = c.post(f'/api/accounts/{aid}/cookies', json={'cookies': {'hatch_sess': 'unknown-updated'}})
        result = response.json()['verification']
    else:
        response = c.post(f'/api/accounts/{aid}/{entry}')
        result = response.json()
    assert response.status_code == 200
    assert result['ok'] is subscription_ok
    assert result['workspace']['vm_state'] == 'UNKNOWN'
    detail = c.get(f'/api/accounts/{aid}').json()['item']
    listed = c.get('/api/accounts').json()['items'][0]
    for item in (detail, listed):
        assert item['auth_state'] == ('valid' if subscription_ok else 'unavailable')
        assert item['status'] == ('ok' if subscription_ok else 'unavailable')
        assert '历史错误' not in (item['auth_error'] or '')
        assert 'private subscription failure' not in str(item)
    assert (store.pick_account() is not None) is subscription_ok
    assert Probe.closed == 1


@pytest.mark.parametrize('scenario', ['supported', 'unsupported', 'offline', 'busy'])
def test_quota_job_preserves_account_validity(runtime, monkeypatch, scenario):
    from app import jobs_keepalive

    client, _, _ = runtime
    aid = imported(client)['items'][0]['id']
    before = store.get(aid)
    calls = []

    def read_quota(account):
        calls.append(account)
        assert service.scheduler.account_active(account)
        if scenario == 'offline':
            raise TimeoutError('offline')
        if scenario == 'unsupported':
            return {'found': False, 'message': 'unsupported'}
        return {'found': True, 'data': {'credits': 0}}

    monkeypatch.setattr(service, 'quota', read_quota)
    if scenario == 'busy':
        with service.scheduler.maintenance([aid]):
            result = jobs_keepalive._run_one_local('quota', aid)
        assert not calls
    else:
        result = jobs_keepalive._run_one_local('quota', aid)
        assert calls == [aid]
    assert result['ok'] == (scenario == 'supported')
    after = store.get(aid)
    for field in ('ok', 'status', 'auth_status', 'last_checked_at'):
        assert before.get(field) == after.get(field)
    if scenario == 'supported':
        assert result['credits'] == 0
        assert store.get_public(aid)['quota'] == result['quota']
    assert not service.scheduler.account_active(aid)


def test_default_route_priority_atomic_switch_and_reset(runtime, monkeypatch):
    c, scheduler, _ = runtime
    path = '/api/proxies/default'
    default = proxies.create('default', {'server': 'http://default.invalid:8000', 'password': 'hidden-secret'})
    own = proxies.create('own', {'server': 'http://own.invalid:8001'})
    a = imported(c, 'route-a')['items'][0]['id']
    b = imported(c, 'route-b', proxy_id=own)['items'][0]['id']
    before = store.get(a)['credential_version']
    assert store.get_public(a)['proxy_source'] == 'direct'
    assert c.put(path, json={}).status_code == 422
    assert c.put(path, json={'proxy_id': 'missing'}).status_code == 400
    closed = []
    monkeypatch.setattr(protocol_pool, 'drop_worker', closed.append)
    with scheduler.maintenance([a]):
        assert c.put(path, json={'proxy_id': default}).status_code == 409
    assert proxies.default_route()['proxy_id'] is None and not closed
    with scheduler.maintenance([b]):
        assert c.put(path, json={'proxy_id': default}).json()['affected'] == 1
    assert closed == [a]
    assert c.put(path, json={'proxy_id': default}).json()['affected'] == 0
    assert store.get(a)['credential_version'] == before + 1
    assert not security.save_validation(a, 'valid', '', version=before)
    assert store.get(a)['auth_state'] == 'pending'
    assert store.get(b)['auth_state'] == 'valid'
    assert service._account_proxy({'id': b})['server'] == 'http://own.invalid:8001'
    assert store.get_public(b)['proxy_source'] == 'account'
    assert store.get_public(a)['proxy_id'] is None
    assert store.get_public(a)['effective_proxy_id'] == default
    assert c.post(f'/api/accounts/{a}/check').json()['ok']
    assert Probe.calls[-1][1] == service._account_proxy({'id': a})
    new = imported(c, 'route-new')['items'][0]['id']
    assert Probe.calls[-1][1]['password'] == 'hidden-secret'
    assert 'hidden-secret' not in c.get('/api/accounts').text
    init_db()
    assert store.get_public(new)['proxy_source'] == 'global'
    route = c.get('/api/proxies').json()
    assert route['default_route'] == {'proxy_id': default, 'inheriting': 2}
    assert next(p for p in route['items'] if p['id'] == default)['account_count'] == 2
    with get_db() as conn:
        assert json.loads(conn.execute("SELECT value FROM app_settings WHERE key='global_egress_proxy_id'").fetchone()[0]) == default
    assert c.post('/api/accounts/network', json={'ids': [b], 'proxy_id': None}).status_code == 200
    assert store.get_proxy(b) == store.get_proxy(a)
    assert c.put(path, json={'proxy_id': None}).json()['affected'] == 3
    assert store.get_proxy(b) is None
    assert c.delete(f'/api/proxies/{default}').status_code == 200
    c.post('/api/logout')
    assert c.put(path, json={'proxy_id': own}).status_code == 401


def test_shared_default_lifecycle_and_no_failover(runtime):
    c, scheduler, _ = runtime
    pid = proxies.create('default', {'server': 'http://default.invalid:8000'})
    other = proxies.create('own', {'server': 'http://own.invalid:8001'})
    assert c.put('/api/proxies/default', json={'proxy_id': pid}).status_code == 200
    assert c.delete(f'/api/proxies/{pid}').status_code == 409
    a = imported(c, 'global-a')['items'][0]['id']
    b = imported(c, 'global-b')['items'][0]['id']
    d = imported(c, 'private', proxy_id=other)['items'][0]['id']
    with scheduler.maintenance([a]):
        assert c.patch(f'/api/proxies/{pid}', json={'enabled': False}).status_code == 409
    Probe.failure = MuseGenerationError('Noise WebSocket connection failed (TimeoutError)')
    result = c.post(f'/api/accounts/{a}/check').json()
    assert result['error_code'] == 'realtime_timeout'
    assert store.get(b)['auth_state'] == 'valid'
    Probe.failure = None
    service._note_account_failure(a, MuseProxyError('offline'))
    assert store.get(b)['auth_state'] == 'proxy_error'
    assert store.get(d)['auth_state'] == 'valid'
    with pytest.raises(MuseProxyError):
        store.get_proxy(b)
    assert not store.has_waitable_accounts(exclude_ids={d})
    assert c.post(f'/api/accounts/{b}/check').json()['ok']
    assert proxies.get_public(pid)['health'] == 'healthy'
    assert c.patch(f'/api/proxies/{pid}', json={'enabled': False}).status_code == 200
    assert store.get(b)['auth_state'] == 'pending'
    with pytest.raises(MuseProxyError):
        store.get_proxy(a, allow_failed=True)
    assert c.patch(f'/api/proxies/{pid}', json={'enabled': True}).status_code == 200
    proxies.mark_failed(other)
    with pytest.raises(MuseProxyError):
        store.get_proxy(d)
    assert store.get_proxy(b)['server'] == 'http://default.invalid:8000'


def test_network_probe_separates_hosts_and_never_sends_account_data(runtime, monkeypatch):
    import requests
    import websockets
    c, _, _ = runtime
    pid = proxies.create('default', {'server': 'http://default.invalid:8000'})
    calls = []
    def probe(session, url, **opts):
        assert session.trust_env is False and not session.cookies
        assert opts['proxies']['https'] == 'http://default.invalid:8000'
        assert not opts['allow_redirects'] and 'cookies' not in opts and 'headers' not in opts
        calls.append(url)
        if len(calls) == 2:
            raise requests.Timeout('private-value')
        response = requests.Response()
        response.status_code = 200 if len(calls) % 2 else 404
        response._content_consumed = True
        return response
    monkeypatch.setattr(requests.Session, 'get', probe)
    websocket_calls = []
    class Socket:
        def __init__(self, url, **options):
            websocket_calls.append((url, options['proxy']))
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(websockets, 'connect', Socket)
    result = c.post(f'/api/proxies/{pid}/check').json()
    assert calls == ['https://muse.ai/', 'https://hatch.metaaivm.com/']
    assert not result['ok'] and result['stages']['site']['ok']
    assert not result['stages']['realtime']['ok'] and 'private-value' not in str(result)
    assert proxies.get_public(pid)['health'] == 'unknown'
    result = c.post(f'/api/proxies/{pid}/check').json()
    assert result['ok'] and result['stages']['websocket']['upgraded']
    assert websocket_calls[0][0] == 'wss://hatch.metaaivm.com/'
    assert websocket_calls[0][1].startswith('http://127.0.0.1:')

    async def denied(relay_url):
        return 401
    monkeypatch.setattr(proxies, '_check_websocket', denied)
    result = c.post(f'/api/proxies/{pid}/check').json()
    assert result['ok'] and not result['stages']['websocket']['ok']
    assert '升级未验证' in result['message']

    async def down(relay_url):
        return 503
    monkeypatch.setattr(proxies, '_check_websocket', down)
    result = c.post(f'/api/proxies/{pid}/check').json()
    assert not result['ok'] and '503' in result['error']
    assert proxies.get_public(pid)['health'] == 'unknown'
