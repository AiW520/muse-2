import json
from functools import lru_cache

import pytest

from app import config
from app.db import init_db
from app.muse_engine import scheduler as dispatch
from app.routers import health, settings
from app.runtime_settings import set_overrides


@pytest.fixture
def runtime(database_url, monkeypatch):
    # This fixture exercises local coordination. A Compose runner also exports
    # REDIS_URL; do not inherit it without executing the app's startup hook.
    cfg = config.Settings(_env_file=None, database_url=database_url, redis_url='')
    cached = lru_cache(maxsize=1)(lambda: cfg)
    monkeypatch.setattr(config, '_base_settings', cached)
    monkeypatch.setattr(health, '_base_settings', cached)
    init_db()
    scheduler = dispatch.GenerationScheduler()
    monkeypatch.setattr(dispatch, 'scheduler', scheduler)
    yield cfg, scheduler
    scheduler.close()


def test_health_and_readiness_support_both_databases(runtime):
    cfg, scheduler = runtime
    assert health.healthz()['ok']
    assert health.readyz().status_code == 200
    scheduler.close()
    response = health.readyz()
    assert response.status_code == 503
    assert json.loads(response.body)['database_ok'] is True


def test_configured_but_unavailable_redis_not_ready(runtime):
    cfg, _ = runtime
    cfg.redis_url = 'redis://secret-user:secret-password@not-real.invalid'
    response = health.readyz()
    assert response.status_code == 503
    assert b'secret' not in response.body
    assert settings._public_config()['coordination_backend'] == 'redis'
    assert 'secret' not in json.dumps(settings._public_config())


def test_configured_redis_requires_initialized_coordinator(runtime):
    cfg, _ = runtime
    cfg.redis_url = 'redis://localhost:6379/0'
    response = health.readyz()
    assert response.status_code == 503
    assert json.loads(response.body)['coordination_ok'] is False


def test_limits_persist_and_reject_invalid_configuration(runtime):
    set_overrides({'per_key_concurrency': 3, 'image_concurrency': 2})
    effective = config.get_settings()
    assert effective.per_key_concurrency == 3
    assert effective.image_concurrency == 2
    assert settings._public_config()['per_key_concurrency'] == 3
    with pytest.raises(ValueError): settings.SettingsPatch(per_key_concurrency=0)
