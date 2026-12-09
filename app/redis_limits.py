"""Atomic capacity leases. Redis failures are fail-closed, never a local fallback."""
import hashlib
import threading
import uuid

import redis


ACQUIRE = '''
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
for i,key in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE',key,'-inf',now)
  if redis.call('ZCARD',key)>=tonumber(ARGV[i+2]) then return 0 end
end
for _,key in ipairs(KEYS) do
  redis.call('ZADD',key,now+tonumber(ARGV[2]),ARGV[1])
  redis.call('PEXPIRE',key,tonumber(ARGV[2])*2)
end
return 1
'''
RENEW = '''
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
for _,key in ipairs(KEYS) do
  local score=redis.call('ZSCORE',key,ARGV[1])
  if not score or tonumber(score)<=now then return 0 end
end
for _,key in ipairs(KEYS) do
  redis.call('ZADD',key,now+tonumber(ARGV[2]),ARGV[1])
  redis.call('PEXPIRE',key,tonumber(ARGV[2])*2)
end
return 1
'''
RELEASE = "for _,key in ipairs(KEYS) do redis.call('ZREM',key,ARGV[1]) end return 1"


class CoordinationUnavailable(RuntimeError):
    pass


class Coordinator:
    def __init__(self, url, namespace='muse', ttl_ms=30000, client=None):
        self.client = client or redis.Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1, decode_responses=True)
        self.prefix = '{muse-'+hashlib.sha256(namespace.encode()).hexdigest()[:16]+'}:'
        self.ttl_ms = ttl_ms
        self._acquire = self.client.register_script(ACQUIRE)
        self._renew = self.client.register_script(RENEW)
        self._release = self.client.register_script(RELEASE)

    def check(self):
        try: self.client.ping()
        except redis.RedisError: raise CoordinationUnavailable('Redis 不可用，已拒绝新任务；未降级为本地限额') from None

    def acquire(self, resources):
        keys = [self.prefix+hashlib.sha256(name.encode()).hexdigest() for name, _ in resources]
        token = uuid.uuid4().hex
        try:
            granted = self._acquire(keys=keys, args=[token,self.ttl_ms,*[cap for _,cap in resources]])
        except redis.RedisError:
            raise CoordinationUnavailable('Redis 不可用，已拒绝新任务；未降级为本地限额') from None
        return Lease(self, keys, token) if granted else None


class Lease:
    def __init__(self, manager, keys, token):
        self.manager, self.keys, self.token = manager, keys, token
        self.stopped, self.lost = threading.Event(), threading.Event()
        self.thread = None

    def renew(self):
        try:
            ok = bool(self.manager._renew(keys=self.keys,args=[self.token,self.manager.ttl_ms]))
        except redis.RedisError:
            ok = False
        if not ok: self.lost.set()
        return ok

    def start(self, on_lost):
        def heartbeat():
            while not self.stopped.wait(self.manager.ttl_ms/3000):
                if not self.renew():
                    on_lost()
                    return
        self.thread = threading.Thread(target=heartbeat, name='muse-lease', daemon=True)
        self.thread.start()

    def release(self):
        self.stopped.set()
        if self.thread: self.thread.join(timeout=2)
        try: self.manager._release(keys=self.keys,args=[self.token])
        except redis.RedisError: pass  # Only expiry can free unreachable slots.
