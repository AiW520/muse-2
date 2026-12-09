"""Never run database tests against the developer's account pool."""
import os
import tempfile
import uuid
import pytest

_test_data = tempfile.TemporaryDirectory(prefix="muse-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_test_data.name}/test.db"
os.environ["SESSION_SECRET"] = "offline-test-session-secret"
os.environ["SIGNUP_CREDENTIALS_KEY"] = "offline-test-credentials-key"
os.environ["MUSE_PROXY_KEY"] = "mprox_offline_test"


def pytest_generate_tests(metafunc):
    if 'database_url' in metafunc.fixturenames:
        backends = ['sqlite'] + (['postgresql'] if os.environ.get('TEST_POSTGRES_URL') else [])
        metafunc.parametrize('database_url', backends, indirect=True)


@pytest.fixture
def database_url(request, tmp_path):
    if request.param == 'sqlite':
        yield f'sqlite:///{tmp_path}/test.db'
        return
    import psycopg
    from psycopg import sql
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    base = os.environ['TEST_POSTGRES_URL']
    schema = 'muse_test_'+uuid.uuid4().hex
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    parts = urlsplit(base)
    query = parse_qsl(parts.query) + [('options','-csearch_path='+schema)]
    try:
        yield urlunsplit(parts._replace(query=urlencode(query)))
    finally:
        from app.postgres import close_pools
        close_pools()
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
