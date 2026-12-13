import json

import httpx
import pytest

from scripts.concurrency_stage import execute, plan, profile


def accounts(count):
    return [dict(id=str(i), enabled=True, auth_state='valid', ok=True, assigned=True,
                 essential_ok=True, status='ok') for i in range(count)]


IDLE = dict(accepting=True, running=0, queued=0, busy_accounts=0)


def test_no_cross_stage_or_insufficient_accounts():
    assert not plan(50, profile(8), IDLE, accounts(50), [])['can_apply']
    assert not plan(20, profile(8), IDLE, accounts(1), [])['can_apply']
    assert plan(20, profile(8), IDLE, accounts(20), [])['can_apply']
    assert plan(50, profile(20), IDLE, accounts(50), [])['can_apply']


@pytest.mark.parametrize('problem', ['authorization', 'proxy', 'global_proxy', 'cooldown', 'busy', 'coordination'])
def test_unready_stage_never_passes_preflight(problem):
    rows, state = accounts(20), dict(IDLE)
    if problem == 'authorization': rows[0]['auth_state'] = 'pending'
    if problem == 'proxy': rows[0]['proxy_id'] = 'missing'
    if problem == 'global_proxy': rows[0]['effective_proxy_id'] = 'missing'
    if problem == 'cooldown': rows[0]['status'] = 'cooling'
    if problem == 'busy': state['running'] = 1
    if problem == 'coordination': state['lease_lost'] = True
    assert not plan(20, profile(8), state, rows, [])['can_apply']


def test_lowering_limit_allowed_while_running_or_accounts_invalid():
    assert plan(8, profile(50), dict(IDLE, running=50), [], [])['can_apply']


def test_dry_run_and_rejected_apply_do_not_patch_and_success_preserves_quota(tmp_path):
    config = {**profile(8), 'acct_daily_quota':30, 'acct_min_interval_sec':20}
    rows = accounts(1)
    writes = []

    def handler(request):
        if request.url.path == '/api/settings':
            if request.method == 'PATCH':
                patch = json.loads(request.content)
                writes.append(patch)
                config.update(patch)
            return httpx.Response(200, json={'config': config})
        if request.url.path.endswith('/scheduler'):
            return httpx.Response(200, json=IDLE)
        if request.url.path == '/api/accounts':
            return httpx.Response(200, json={'items':rows, 'pages':1})
        if request.url.path == '/api/proxies':
            return httpx.Response(200, json={'items':[]})
        raise AssertionError('Unexpected request')

    with httpx.Client(transport=httpx.MockTransport(handler), base_url='http://localhost') as client:
        assert not execute(client, stage=20, apply=True, backup_dir=tmp_path)['applied']
        rows[:] = accounts(20)
        assert execute(client, stage=20, backup_dir=tmp_path)['can_apply']
        assert not writes and not list(tmp_path.iterdir())
        report = execute(client, stage=20, apply=True, backup_dir=tmp_path)
    assert report['applied']
    assert writes == [profile(20)]
    assert config['acct_daily_quota'] == 30 and config['acct_min_interval_sec'] == 20
    assert json.loads(next(tmp_path.iterdir()).read_text()) == profile(8)
