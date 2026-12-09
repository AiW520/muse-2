"""Offline gateway benchmark: ASGI clients -> actual scheduler/store -> local HTTP mock.

Run: python -m scripts.benchmark_gateway --output report.json
Optional TEST_POSTGRES_URL / TEST_REDIS_URL use isolated schemas/namespaces.
No authorized accounts or actual Muse traffic are used.
"""
import argparse
import asyncio
from collections import Counter
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
import platform
from pathlib import Path
import resource
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


def percentile(values, fraction):
    values = sorted(values)
    return round(values[min(len(values)-1, int((len(values)-1)*fraction))]*1000, 2) if values else None


def run(clients, capacity, delay, *, queue_capacity=None, rounds=1, key_count=1):
    with tempfile.TemporaryDirectory(prefix='muse-benchmark-') as folder:
        os.environ.update(DATABASE_URL='sqlite:///'+folder+'/benchmark.db',
                          SESSION_SECRET=secrets.token_hex(32), SIGNUP_CREDENTIALS_KEY=secrets.token_hex(32),
                          MUSE_PROXY_KEY='mprox_'+secrets.token_hex(24), MUSE_DATA_DIR=folder)
        schema, target = None, os.environ.get('TEST_POSTGRES_URL')
        if target:
            import psycopg
            from psycopg import sql
            schema = 'muse_bench_'+secrets.token_hex(12)
            with psycopg.connect(target, autocommit=True) as conn:
                conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            parts = urlsplit(target)
            os.environ['DATABASE_URL'] = urlunsplit(parts._replace(query=urlencode(parse_qsl(parts.query)+[('options','-csearch_path='+schema)])))
        try:
            return exercise(clients, capacity, delay, queue_capacity=queue_capacity,
                            rounds=rounds, key_count=key_count)
        finally:
            if schema:
                from app.postgres import close_pools
                close_pools()
                with psycopg.connect(target, autocommit=True) as conn:
                    conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def exercise(clients, capacity, delay, *, queue_capacity=None, rounds=1, key_count=1):
    import httpx
    from fastapi import FastAPI
    from app import config
    from app.db import init_db
    from app.pool import store
    from app.account_security import save_validation
    from app.muse_engine import service
    from app.muse_engine.scheduler import GenerationScheduler
    from app.routers import v1
    from app.redis_limits import Coordinator
    from app import api_keys

    queue_capacity = clients if queue_capacity is None else queue_capacity
    settings = config.Settings(_env_file=None, database_url=os.environ['DATABASE_URL'],
        engine_concurrency=capacity, max_concurrency=capacity, per_key_concurrency=capacity,
        chat_concurrency=capacity, generation_queue_capacity=queue_capacity, queue_wait_sec=120,
        acct_min_interval_sec=0, acct_daily_quota=0, acct_global_daily_cap=0, proxies='')
    config._base_settings = lru_cache(maxsize=1)(lambda: settings)
    init_db()
    for i in range(capacity):
        aid = store.add_account(cookies={'hatch_sess':f'offline-{i}'}, assigned=True)['id']
        save_validation(aid, 'valid', '', {'status':'assigned','vm_state':'RUNNING'})
    coordinator = None
    if os.environ.get('TEST_REDIS_URL'):
        coordinator = Coordinator(os.environ['TEST_REDIS_URL'], 'benchmark-'+secrets.token_hex(16))
        coordinator.check()
    keys = [api_keys.create_key(name=f'offline-benchmark-{i}', models_allow=['muse-spark'])
            for i in range(key_count)]
    waits, account_waits = [], []
    peak_queued = 0
    class MeasuredScheduler(GenerationScheduler):
        def submit(self, work, **kwargs):
            nonlocal peak_queued
            submitted = time.perf_counter()
            def measured():
                waits.append(time.perf_counter()-submitted)
                return work()
            result = super().submit(measured, **kwargs)
            peak_queued = max(peak_queued, self.snapshot()['queued'])
            return result
        def acquire_account(self, *args, **kwargs):
            start = time.perf_counter()
            account = super().acquire_account(*args, **kwargs)
            account_waits.append(time.perf_counter()-start)
            return account
    scheduler = MeasuredScheduler(capacity, queue_capacity, coordinator)
    service.scheduler = scheduler
    service._renew_if_needed = lambda a, **kw: (a['cookies'], {})
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            time.sleep(delay)
            body = json.dumps({'text': payload['prompt']}).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *args): pass
    class MockServer(ThreadingHTTPServer):
        request_queue_size = 1024
        daemon_threads = True
    upstream = MockServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    guard, busy = threading.Lock(), set()
    peak = 0
    calls = Counter()
    overlaps = 0
    class Engine:
        def start(self): pass
        def chat_stream(self, cookies, prompt, expires, *, account_id, **kwargs):
            nonlocal peak, overlaps
            with guard:
                if account_id in busy: overlaps += 1
                assert account_id not in busy, 'account overlap'
                busy.add(account_id); peak = max(peak,len(busy))
                calls[prompt] += 1
            connection = http.client.HTTPConnection(*upstream.server_address, timeout=10)
            try:
                connection.request('POST','/mock', body=json.dumps({'prompt':prompt}),headers={'Content-Type':'application/json'})
                response = connection.getresponse()
                assert response.status == 200
                yield json.loads(response.read())['text']
            finally:
                connection.close()
                with guard: busy.remove(account_id)
    service.get_engine = lambda: Engine()
    app = FastAPI(); app.include_router(v1.router)
    latencies, success_latencies, statuses, error_codes = [], [], Counter(), Counter()
    mismatches = 0
    loop_lags = []
    peak_threads, stop = threading.active_count(), threading.Event()
    def monitor():
        nonlocal peak_threads
        while not stop.wait(0.01): peak_threads = max(peak_threads, threading.active_count())
    monitor_thread = threading.Thread(target=monitor, daemon=True); monitor_thread.start()
    async def requests():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline',
                trust_env=False) as client:
            async def one(index):
                nonlocal mismatches
                start = time.perf_counter()
                try:
                    # prompt is echoed by the mock to detect cross-request results.
                    prompt = f'mock {index}'
                    response = await client.post('/v1/chat/completions',
                        headers={'Authorization':'Bearer '+keys[index % key_count]['token']},
                        json={'model':'muse-spark','prompt':prompt})
                    statuses[str(response.status_code)] += 1
                    if response.status_code == 200:
                        success_latencies.append(time.perf_counter()-start)
                        if response.json()['choices'][0]['message']['content'] != prompt:
                            mismatches += 1
                    else:
                        data = response.json()
                        error = data.get('error') or data.get('detail', {}).get('error', {})
                        error_codes[str(error.get('code', 'unknown'))] += 1
                except Exception as exc: statuses[type(exc).__name__] += 1
                finally: latencies.append(time.perf_counter()-start)
            async def lag_monitor():
                while True:
                    tick = time.perf_counter()
                    await asyncio.sleep(.02)
                    loop_lags.append(max(0, time.perf_counter()-tick-.02))
            monitor_task = asyncio.create_task(lag_monitor())
            try:
                for wave in range(rounds):
                    await asyncio.gather(*(one(wave*clients+i) for i in range(clients)))
            finally:
                monitor_task.cancel()
                await asyncio.gather(monitor_task, return_exceptions=True)
    start, cpu = time.perf_counter(), time.process_time()
    try:
        asyncio.run(requests())
        elapsed, cpu_seconds = time.perf_counter()-start, time.process_time()-cpu
        idle = scheduler.wait_idle(10)
        key_used = sum(k['quota_used'] for k in api_keys.list_keys())
        account_used = sum(a['use_count'] for a in store.list_raw())
        final = scheduler.snapshot()
        count = clients*rounds
        invariants = {
            'accounts_serial': overlaps == 0,
            'capacity_respected': peak <= capacity,
            'queue_bounded': peak_queued <= queue_capacity,
            'no_duplicate_execution': all(n == 1 for n in calls.values()),
            'responses_match_requests': mismatches == 0,
            'accounting_matches_success': key_used == account_used == statuses['200'] == sum(calls.values()),
            'fully_drained': idle and final['running'] == final['queued'] == final['busy_accounts'] == 0,
            'only_expected_responses': sum(statuses.values()) == count and
                set(statuses) <= {'200', '429'} and set(error_codes) <= {'queue_full'},
        }
        memory = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform != 'darwin': memory *= 1024
        return {'clients': clients, 'rounds': rounds, 'requests': count,
            'execution_capacity': capacity, 'mock_accounts': capacity,
            'queue_capacity': queue_capacity, 'key_count': key_count, 'auth': 'database_api_key',
            'mock_delay_ms': delay*1000, 'elapsed_sec': round(elapsed,3),
            'throughput_requests_sec': round(count/elapsed,2),
            'successful_requests_sec': round(statuses['200']/elapsed,2),
            'status_counts':dict(statuses), 'error_codes':dict(error_codes),
            'error_rate': round(1-statuses['200']/count,5),
            'latency_ms':{p:percentile(latencies,f) for p,f in [('p50',.5),('p95',.95),('p99',.99)]},
            'success_latency_ms':{p:percentile(success_latencies,f) for p,f in [('p50',.5),('p95',.95),('p99',.99)]},
            'queue_wait_ms':{p:percentile(waits,f) for p,f in [('p50',.5),('p95',.95),('p99',.99)]},
            'account_wait_ms':{p:percentile(account_waits,f) for p,f in [('p50',.5),('p95',.95),('p99',.99)]},
            'event_loop_lag_ms':{p:percentile(loop_lags,f) for p,f in [('p50',.5),('p95',.95),('max',1)]},
            'peak_queued':peak_queued, 'key_calls_charged':key_used,
            'account_calls':account_used, 'upstream_calls':sum(calls.values()),
            'invariants':invariants, 'passed':all(invariants.values()),
            'peak_active_accounts':peak, 'peak_threads':peak_threads,
            'process_peak_rss_mib':round(memory/1048576,2), 'cpu_seconds':round(cpu_seconds,3),
            'cpu_average_one_core_percent':round(cpu_seconds/elapsed*100,1),
            'database':'postgresql' if os.environ.get('TEST_POSTGRES_URL') else 'sqlite',
            'coordination':'redis' if coordinator else 'local'}
    finally:
        stop.set(); monitor_thread.join(timeout=1)
        deadline = time.monotonic()+10
        while scheduler.snapshot()['running'] and time.monotonic() < deadline: time.sleep(.01)
        scheduler.close(); upstream.shutdown(); upstream.server_close()
        if coordinator:
            keys = list(coordinator.client.scan_iter(match=coordinator.prefix+'*'))
            if keys: coordinator.client.delete(*keys)
            coordinator.client.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--clients', type=int, choices=[100,500,1000])
    parser.add_argument('--capacity', type=int, default=16)
    parser.add_argument('--stages', type=int, nargs='+', help='Sequential capacities, e.g. 8 20 50')
    parser.add_argument('--queue-capacity', type=int, help='Default: client count; lower for overload testing')
    parser.add_argument('--rounds', type=int, default=1)
    parser.add_argument('--key-count', type=int, default=1)
    parser.add_argument('--delay-ms', type=float, default=50)
    parser.add_argument('--output', type=Path, default=Path('benchmark.json'))
    args = parser.parse_args()
    if not 1 <= args.capacity <= 100: parser.error('capacity must be between 1 and 100')
    if args.stages and (args.clients or any(not 1 <= n <= 100 for n in args.stages)):
        parser.error('stages must be between 1 and 100, without --clients')
    if args.queue_capacity is not None and not 0 <= args.queue_capacity <= 10000:
        parser.error('queue-capacity must be between 0 and 10000')
    if not 1 <= args.rounds <= 100 or not 1 <= args.key_count <= 100:
        parser.error('rounds and key-count must be between 1 and 100')
    if not 0 <= args.delay_ms <= 1000: parser.error('delay-ms must be between 0 and 1000')
    if args.clients:
        report = run(args.clients,args.capacity,args.delay_ms/1000,
                     queue_capacity=args.queue_capacity, rounds=args.rounds, key_count=args.key_count)
        print(json.dumps(report))
        if not report['passed']: sys.exit(1)
    else:
        results = []
        report = {'started_at':datetime.now(timezone.utc).isoformat(),
            'environment': {'python':platform.python_version(), 'os':platform.system(),
                            'architecture':platform.machine(), 'logical_cpus':os.cpu_count()},
            'scope':'Local ASGI load generator + gateway + HTTP mock in one process. Not Muse capacity.',
            'limitations':'Burst/repeated waves, not network ingress capacity; RSS/CPU include mock and clients. Queue time measured from submit to work start, account acquisition measured separately. Mock bypasses Muse authentication, Noise and media transfers; account daily limits/spacing disabled in isolated DB only.',
            'complete':False, 'results':results}
        args.output.parent.mkdir(parents=True,exist_ok=True)
        def save():
            args.output.write_text(json.dumps(report,indent=2)+'\n')
        save()
        for capacity in args.stages or [args.capacity]:
            for size in [100,500,1000]:
                command = [sys.executable,'-m','scripts.benchmark_gateway','--clients',str(size),
                    '--capacity',str(capacity),'--delay-ms',str(args.delay_ms),
                    '--rounds',str(args.rounds),'--key-count',str(args.key_count)]
                if args.queue_capacity is not None: command += ['--queue-capacity',str(args.queue_capacity)]
                result = subprocess.run(command, capture_output=True,text=True,timeout=max(300, args.rounds*180))
                if not result.stdout.strip():
                    raise RuntimeError('Benchmark child produced no report: '+result.stderr[-2000:])
                results.append(json.loads(result.stdout))
                save()
                if result.returncode:
                    raise RuntimeError('Benchmark failed; partial results saved to '+str(args.output))
                row = results[-1]
                print(f'{capacity} slots / {size} mock clients: {row["successful_requests_sec"]} success/s, '
                      f'peak {row["peak_active_accounts"]}, errors {row["error_rate"]}', flush=True)
        report['complete'] = True
        save()
