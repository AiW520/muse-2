"""Inspect/apply a local gateway capacity stage; never generates upstream traffic.

Default is read-only. Run --stage 8/20/50, then --apply after that stage's
acceptance is prepared. Increasing requires enough validated accounts and an
idle scheduler. Decreases drain existing work without replacing account locks.
Only concurrency/queue fields are changed; account quotas remain untouched.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

STAGES = (8, 20, 50)
LIMIT_FIELDS = ('engine_concurrency', 'max_concurrency', 'per_key_concurrency',
                'chat_concurrency', 'image_concurrency', 'video_concurrency')
FIELDS = (*LIMIT_FIELDS, 'generation_queue_capacity', 'queue_wait_sec')


def profile(stage: int) -> dict:
    if stage not in STAGES:
        raise ValueError('stage must be 8, 20 or 50')
    return {**dict.fromkeys(LIMIT_FIELDS, stage),
            'generation_queue_capacity': 64 if stage < 50 else 100,
            'queue_wait_sec': 120}


def validated_accounts(accounts, proxies):
    """A conservative preflight, not a live authorization or remaining-quota query."""
    networks = {p['id']: p for p in proxies}
    counts = Counter()
    seen = set()
    for account in accounts:
        if account['id'] in seen:
            continue
        seen.add(account['id'])
        pid = account.get('effective_proxy_id') or account.get('proxy_id')
        if not account.get('enabled'):
            counts['disabled'] += 1
        elif (account.get('auth_state') != 'valid' or account.get('ok') is not True
              or account.get('assigned') is not True or not account.get('essential_ok')):
            counts['authorization_not_ready'] += 1
        elif account.get('status') == 'cooling':
            counts['cooling'] += 1
        elif pid and (
            not networks.get(pid, {}).get('enabled')
            or networks.get(pid, {}).get('health') != 'healthy'
        ):
            counts['proxy_not_verified'] += 1
        else:
            counts['validated'] += 1
    return dict(counts)


def plan(stage, config, scheduler, accounts, proxies):
    desired = profile(stage)
    counts = validated_accounts(accounts, proxies)
    increasing = any(desired[k] > config[k] for k in LIMIT_FIELDS)
    blockers = []
    current = min(config['engine_concurrency'], config['max_concurrency'])
    if increasing:
        if not scheduler.get('accepting') or scheduler.get('lease_lost'):
            blockers.append('调度器未就绪')
        if any(scheduler.get(k, 0) for k in ('running', 'queued', 'busy_accounts')):
            blockers.append('先停止外部进流量并等待任务排空，再提升容量')
        if counts.get('validated', 0) < stage:
            blockers.append(f'需至少 {stage} 个验证通过且代理健康的账号，当前 {counts.get("validated", 0)} 个')
        previous = STAGES[max(0, STAGES.index(stage)-1)]
        if stage != 8 and current < previous:
            blockers.append(f'先完成 {previous} 档验收，禁止跨档提升')
    return {'stage': stage, 'current_execution_limit': current, 'increasing': increasing,
            'accounts': counts, 'blockers': blockers, 'can_apply': not blockers,
            'before': {k: config[k] for k in FIELDS}, 'proposed': desired,
            'notice': '账号数仅为预检；额度、最小调用间隔及真实上游并发仍需验收。不会更改每日额度或重试限流请求。'}


def execute(client, *, stage, apply=False, backup_dir=Path('.tmp/deployment')):
    def get(path, **kwargs):
        response = client.get(path, **kwargs)
        response.raise_for_status()
        return response.json()

    config = get('/api/settings')['config']
    scheduler = get('/api/settings/scheduler')
    accounts = []
    page = 1
    while True:
        batch = get('/api/accounts', params={'page':page, 'page_size':200})
        accounts.extend(batch['items'])
        if page >= batch['pages']:
            break
        page += 1
    report = plan(stage, config, scheduler, accounts, get('/api/proxies')['items'])
    report['applied'] = False
    if not apply or not report['can_apply']:
        return report
    # Snapshot contains only the eight non-secret tuning fields, never credentials.
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / ('concurrency-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'.json')
    backup.write_text(json.dumps(report['before'], indent=2)+'\n')
    report['backup'] = str(backup)
    response = client.patch('/api/settings', json=report['proposed'])
    response.raise_for_status()
    actual = get('/api/settings')['config']
    if any(actual[k] != v for k, v in report['proposed'].items()):
        raise RuntimeError('配置回读不一致，请使用备份检查并恢复设置')
    report['applied'] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', type=int, choices=STAGES, required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--base-url', default='http://127.0.0.1:8090')
    args = parser.parse_args()
    origin = urlsplit(args.base_url)
    if (origin.scheme not in {'http','https'} or origin.hostname not in {'127.0.0.1','localhost','::1'}
            or origin.username or origin.password or origin.query or origin.fragment
            or origin.path not in {'','/'}):
        parser.error('Run on the gateway host using its loopback URL; remote login is not supported.')
    from app.config import get_settings
    from app.runtime_settings import admin_password
    with httpx.Client(base_url=args.base_url, trust_env=False, timeout=30) as client:
        cfg = get_settings()
        client.post('/api/login', json={'user':cfg.admin_user, 'password':admin_password()}).raise_for_status()
        report = execute(client, stage=args.stage, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.apply and not report['applied']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
