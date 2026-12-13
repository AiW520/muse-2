"""Real media publication and restart-safe, bounded retention cleanup.

Network and file operations are synchronous; routers offload them. Configs are
immutable so old objects always retain their original deletion destination.
"""
from contextlib import contextmanager
import logging
import mimetypes
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit
import uuid

from app.credentials import encrypt_dict, decrypt_dict
from app.db import get_db, begin_write

RETENTION_SECONDS = 12 * 60 * 60
MAX_BYTES = 512 * 1024 * 1024
logger = logging.getLogger(__name__)
_upload_slots = threading.BoundedSemaphore(4)
_inflight_lock = threading.Lock()
_inflight: set[str] = set()
_cleanup_lock = threading.Lock()
_stop = threading.Event()
_thread = None


class StorageError(Exception):
    code = 'object_storage_error'
    status_code = 502


class MediaExpired(StorageError):
    code = 'media_expired'
    status_code = 410


def _now():
    return int(time.time())


def _config(row):
    value = decrypt_dict(row['config_enc'])
    if not value:
        raise StorageError('存储配置无法解密，请恢复原凭证加密密钥')
    return value


def _public(row):
    c = _config(row)
    return {k: c[k] for k in ('endpoint', 'bucket', 'prefix', 'public_base')} | {
        'id': row['id'], 'provider': 'aliyun_oss', 'access_key_set': bool(c['access_key']),
        'secret_key_set': bool(c['secret_key']), 'active': bool(row['active']),
        'checked_at': row['checked_at'], 'created_at': row['created_at']}


def get_config(cid):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM object_storage_configs WHERE id=?', (cid,)).fetchone()
    if not row:
        raise StorageError('存储配置不存在')
    return dict(row)


def save_config(data):
    c = {k: str(data.get(k) or '').strip() for k in
         ('endpoint', 'bucket', 'prefix', 'public_base', 'access_key', 'secret_key')}
    # Carry write-only secrets only when explicitly editing this immutable version.
    if data.get('source_id'):
        old = _config(get_config(data['source_id']))
        for key in ('access_key', 'secret_key'):
            c[key] = c[key] or old[key]
    endpoint = urlsplit(c['endpoint'])
    if (endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.port or endpoint.query or endpoint.fragment
            or endpoint.path not in ('', '/')
            or not re.fullmatch(r'oss-[a-z0-9-]+\.aliyuncs\.com', endpoint.hostname)):
        raise ValueError('Endpoint 请填写 HTTPS 阿里云 OSS 区域地址，例如 https://oss-cn-hangzhou.aliyuncs.com')
    c['endpoint'] = 'https://' + endpoint.hostname
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', c['bucket']):
        raise ValueError('Bucket 名称无效')
    c['prefix'] = c['prefix'].strip('/') or 'muse-generated'
    if not re.fullmatch(r'[A-Za-z0-9_/-]{1,120}', c['prefix']):
        raise ValueError('对象前缀仅支持字母、数字、下划线、连字符和斜杠')
    if not c['access_key'] or not c['secret_key']:
        raise ValueError('AccessKey ID 和 Secret 必填')
    if c['public_base']:
        public = urlsplit(c['public_base'])
        if (public.scheme != 'https' or not public.hostname or public.username or public.password
                or public.port or public.query or public.fragment or public.path not in ('', '/')):
            raise ValueError('自定义域名须为 HTTPS 根地址，不含路径、查询参数或用户名')
        c['public_base'] = c['public_base'].rstrip('/')
    cid = 'oss_' + uuid.uuid4().hex
    with get_db() as conn:
        conn.execute('INSERT INTO object_storage_configs(id,config_enc,created_at) VALUES(?,?,?)',
                     (cid, encrypt_dict(c), _now()))
    return _public(get_config(cid))


@contextmanager
def _client(c):
    from app.storage_clients import OSSClient
    client = OSSClient(c)
    try:
        yield client
    finally:
        client.close()


def _safe_error(exc):
    # Never persist SDK exception text: it may contain signed URLs/credentials.
    if isinstance(exc, StorageError):
        return str(exc)
    status = getattr(exc, 'status', None)
    return f'OSS 操作失败（{type(exc).__name__}' + (f'，HTTP {status}' if isinstance(status, int) else '') + '）；请检查网络、权限和 Bucket 策略'


def _url(c, key):
    host = urlsplit(c['endpoint']).hostname.replace('-internal.', '.')
    base = c['public_base'] or f"https://{c['bucket']}.{host}"
    return base + '/' + quote(key, safe='/')


def lookup(filename):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM media_objects WHERE filename=?', (filename,)).fetchone()
    return dict(row) if row else None


def _register(filename, config_id, c, size, mime, *, probe=False):
    now = _now()
    key = f"{c['prefix']}/{uuid.uuid4().hex}/{filename}"
    expires = now if probe else now + RETENTION_SECONDS
    with get_db() as conn:
        conn.execute('''INSERT INTO media_objects(filename,config_id,object_key,state,created_at,
                        expires_at,next_cleanup_at,bytes,mime,is_probe)
                        VALUES(?,?,?,'uploading',?,?,?,?,?,?)''',
                     (filename, config_id, key, now, expires, expires, size, mime, int(probe)))
    return key


def _anonymous_check(url, expected):
    import httpx
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=20) as client:
        with client.stream('GET', url) as response:
            response.raise_for_status()
            result = b''
            for chunk in response.iter_bytes(chunk_size=128):
                result += chunk
                if len(result) > len(expected):
                    raise StorageError('公开域名返回了错误内容，请检查域名是否绑定到当前 Bucket')
            if result != expected:
                raise StorageError('公开域名校验失败，请检查域名绑定和访问权限')


def check_config(cid):
    c = _config(get_config(cid))
    filename = 'probe-' + uuid.uuid4().hex + '.txt'
    payload = uuid.uuid4().hex.encode()
    key = None
    with _upload_slots:
        with _inflight_lock:
            _inflight.add(filename)
        try:
            with _client(c) as client:
                client.validate_bucket()
                key = _register(filename, cid, c, len(payload), 'text/plain', probe=True)
                with tempfile.TemporaryDirectory(prefix='muse-oss-probe-') as folder:
                    path = Path(folder) / filename
                    path.write_bytes(payload)
                    client.put(key, path, 'text/plain')
                if client.head(key) != len(payload):
                    raise StorageError('OSS 上传校验大小不一致')
                _anonymous_check(_url(c, key), payload)
                client.delete(key)
            with get_db() as conn:
                conn.execute("UPDATE media_objects SET state='deleted',deleted_at=? WHERE filename=?", (_now(), filename))
                conn.execute('UPDATE object_storage_configs SET checked_at=? WHERE id=?', (_now(), cid))
        except Exception as exc:
            with get_db() as conn:
                conn.execute('UPDATE object_storage_configs SET checked_at=NULL WHERE id=?', (cid,))
                if key:
                    conn.execute("UPDATE media_objects SET state='upload_failed',last_error=? WHERE filename=?", (_safe_error(exc), filename))
            raise StorageError(_safe_error(exc)) from None
        finally:
            with _inflight_lock:
                _inflight.discard(filename)
    return {'ok': True, 'message': '上传、大小、匿名直链访问和删除均已验证', 'config': _public(get_config(cid))}


def activate(cid):
    # Recheck immediately; a previously checked bucket may have changed policy.
    check_config(cid)
    with get_db() as conn:
        begin_write(conn)
        conn.execute('UPDATE object_storage_configs SET active=0 WHERE active=1')
        conn.execute('UPDATE object_storage_configs SET active=1 WHERE id=?', (cid,))
    return status()


def disable():
    with get_db() as conn:
        conn.execute('UPDATE object_storage_configs SET active=0 WHERE active=1')
    return status()


def publish(res):
    """Called only after successful generation/release; never retry the model."""
    with get_db() as conn:
        row = conn.execute('SELECT * FROM object_storage_configs WHERE active=1').fetchone()
    if not row:
        return res
    filename = res['filename']
    from app.media_rewrite import is_safe_media_name
    from app.muse_engine.service import media_path
    if not is_safe_media_name(filename):
        raise StorageError('生成文件名无效')
    path = Path(media_path(filename))
    if path.is_symlink() or not path.is_file():
        raise StorageError('生成文件不可读取，未上传 OSS')
    size = path.stat().st_size
    c = _config(row)
    # Even rejected/ambiguous uploads have a durable record for local cleanup.
    with _upload_slots:
        with _inflight_lock:
            _inflight.add(filename)
        key = None
        try:
            mime = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
            key = _register(filename, row['id'], c, size, mime)
            if not 0 < size <= MAX_BYTES:
                raise StorageError('OSS 单文件须为 1 字节至 512 MiB；已保留本地文件等待清理')
            with _client(c) as client:
                client.validate_bucket()
                client.put(key, path, mime)
                if client.head(key) != size:
                    raise StorageError('OSS 文件大小校验失败')
            with get_db() as conn:
                conn.execute("UPDATE media_objects SET state='ready',last_error=NULL WHERE filename=?", (filename,))
        except Exception as exc:
            if key:
                with get_db() as conn:
                    conn.execute("UPDATE media_objects SET state='upload_failed',last_error=? WHERE filename=?", (_safe_error(exc), filename))
            raise StorageError('上游已生成，但对象存储上传失败；不会自动重复生成。' + _safe_error(exc)) from None
        finally:
            with _inflight_lock:
                _inflight.discard(filename)
    return res


def delivery(filename):
    row = lookup(filename)
    if not row:
        return None
    if row['expires_at'] <= _now() or row['state'] in ('deleting', 'deleted'):
        raise MediaExpired('图片或视频已超过 12 小时保留期')
    if row['state'] != 'ready':
        raise StorageError('媒体尚未上传成功；请检查对象存储状态')
    c = _config(get_config(row['config_id']))
    return {'url': _url(c, row['object_key']), 'expires_at': row['expires_at'], 'storage': 'aliyun_oss'}


def cleanup_once(limit=100):
    if not _cleanup_lock.acquire(blocking=False):
        return {'deleted': 0, 'failed': 0, 'busy': True}
    deleted = failed = 0
    try:
        now = _now()
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM media_objects WHERE state<>'deleted' AND expires_at<=? AND next_cleanup_at<=? ORDER BY next_cleanup_at LIMIT ?", (now, now, limit)).fetchall()
        for row in rows:
            filename = row['filename']
            with _inflight_lock:
                if filename in _inflight:
                    continue
            with get_db() as conn:
                claimed = conn.execute("UPDATE media_objects SET state='deleting',next_cleanup_at=?,cleanup_attempts=cleanup_attempts+1 WHERE filename=? AND state<>'deleted' AND next_cleanup_at<=?", (now + 300, filename, now)).rowcount
            if not claimed:
                continue
            try:
                c = _config(get_config(row['config_id']))
                with _client(c) as client:
                    client.validate_retention()
                    client.delete(row['object_key'])
                if not row['is_probe']:
                    from app.muse_engine.service import media_path
                    from app.media_rewrite import is_safe_media_name
                    if not is_safe_media_name(filename):
                        raise StorageError('清理记录中的文件名无效')
                    Path(media_path(filename)).unlink(missing_ok=True)
                with get_db() as conn:
                    conn.execute("UPDATE media_objects SET state='deleted',deleted_at=?,last_error=NULL WHERE filename=?", (_now(), filename))
                deleted += 1
            except Exception as exc:
                with get_db() as conn:
                    conn.execute("UPDATE media_objects SET last_error=?,next_cleanup_at=? WHERE filename=?", (_safe_error(exc), _now() + min(3600, 60 * 2 ** min(row['cleanup_attempts'], 6)), filename))
                failed += 1
        return {'deleted': deleted, 'failed': failed, 'busy': False}
    finally:
        _cleanup_lock.release()


def status():
    now = _now()
    with get_db() as conn:
        configs = conn.execute('SELECT * FROM object_storage_configs ORDER BY created_at DESC,id DESC').fetchall()
        counts = conn.execute("SELECT state,COUNT(*) AS count,COALESCE(SUM(bytes),0) AS bytes FROM media_objects WHERE is_probe=0 GROUP BY state").fetchall()
        overdue = conn.execute("SELECT COUNT(*) FROM media_objects WHERE state<>'deleted' AND expires_at<=?", (now,)).fetchone()[0]
        errors = conn.execute('SELECT filename,state,expires_at,cleanup_attempts,last_error FROM media_objects WHERE last_error IS NOT NULL ORDER BY expires_at LIMIT 20').fetchall()
    return {'configs': [_public(row) for row in configs], 'retention_seconds': RETENTION_SECONDS,
            'stats': [dict(row) for row in counts], 'pending_cleanup': overdue,
            'errors': [dict(row) for row in errors], 'cleanup_running': bool(_thread and _thread.is_alive()),
            'enabled': any(row['active'] for row in configs)}


def start_cleanup():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    def run():
        while not _stop.is_set():
            try:
                result = cleanup_once()
                if result['deleted'] + result['failed'] >= 100:
                    continue
            except Exception:
                logger.error('对象存储清理扫描失败；将在下个周期重试')
            _stop.wait(60)
    _thread = threading.Thread(target=run, name='media-retention', daemon=True)
    _thread.start()


def stop_cleanup():
    _stop.set()
    if _thread:
        _thread.join(timeout=5)
    return not (_thread and _thread.is_alive())
