"""PostgreSQL DB-API adapter. Only parameter markers differ; SQL stays explicit."""
import threading
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool


class Row(dict):
    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


def bind_sql(sql):
    """Translate qmark placeholders outside SQL literals; escape literal percent."""
    result, quote, index = [], None, 0
    while index < len(sql):
        char = sql[index]
        if char == '%':
            result.append('%%')
        elif quote:
            result.append(char)
            if char == quote:
                if index+1 < len(sql) and sql[index+1] == quote:
                    result.append(quote); index += 1
                else:
                    quote = None
        elif char in ("'", '"'):
            quote = char; result.append(char)
        elif char == '?':
            result.append('%s')
        else:
            result.append(char)
        index += 1
    return ''.join(result)


class Connection:
    dialect = 'postgresql'
    def __init__(self, raw): self.raw = raw
    def execute(self, sql, parameters=None):
        return self.raw.execute(bind_sql(sql) if parameters is not None else sql, parameters)
    def executemany(self, sql, parameters):
        cursor = self.raw.cursor()
        cursor.executemany(bind_sql(sql), parameters)
        return cursor
    def commit(self): self.raw.commit()
    def rollback(self): self.raw.rollback()
    def close(self): self.raw.close()


_guard = threading.Lock()
_pools: dict[str, ConnectionPool] = {}


def pool(url):
    with _guard:
        if url not in _pools:
            from app.config import _base_settings
            _pools[url] = ConnectionPool(url, min_size=0, max_size=_base_settings().database_pool_size,
                                        timeout=10, kwargs={'row_factory': row_factory, 'connect_timeout': 5},
                                        check=ConnectionPool.check_connection, open=True)
        return _pools[url]


@contextmanager
def connection(url):
    with pool(url).connection() as raw:
        yield Connection(raw)


def close_pools():
    with _guard:
        values = list(_pools.values()); _pools.clear()
    for value in values: value.close()


class DatabaseInstanceLock:
    """Cross-host single-instance guard until distributed execution is enabled."""
    def __init__(self, url):
        self.url, self.raw = url, None
        self.lost = threading.Event()
        self._stopped = threading.Event()
        self._monitor = None
    def acquire(self):
        self.raw = psycopg.connect(self.url, autocommit=True, connect_timeout=5,
                                  keepalives_idle=2, keepalives_interval=1, keepalives_count=2,
                                  tcp_user_timeout=5000)
        acquired = self.raw.execute("SELECT pg_try_advisory_lock(hashtextextended(current_database() || ':' || current_schema() || ':muse-runtime', 0))").fetchone()[0]
        if not acquired:
            self.release()
            raise RuntimeError('This data store is already in use. Run exactly one server worker; distributed execution is not yet enabled.')
        return self

    def start_monitor(self, on_lost, interval=1):
        """Never reconnect/reacquire silently after loss of exclusive ownership."""
        def monitor():
            while not self._stopped.wait(interval):
                try:
                    self.raw.execute('SELECT 1')
                except (psycopg.Error, AttributeError):
                    if not self._stopped.is_set():
                        self.lost.set()
                        on_lost()
                    return
        self._monitor = threading.Thread(target=monitor, name='muse-db-guard', daemon=True)
        self._monitor.start()

    def release(self):
        self._stopped.set()
        if self._monitor: self._monitor.join(timeout=6)
        if self.raw: self.raw.close(); self.raw = None
