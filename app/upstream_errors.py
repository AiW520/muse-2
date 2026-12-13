"""Sanitized upstream errors. Never attach response bodies or credentials."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from app.muse_engine.engine import MuseAuthError, MuseGenerationError, MuseProxyError


class UpstreamHTTPError(MuseGenerationError):
    def __init__(self, status: int, retry_after: int | None = None):
        self.status_code = status
        self.retry_after = retry_after
        super().__init__(f'Upstream HTTP {status}')


def retry_seconds(value: str | None) -> int:
    if value is None:
        return 60
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = 60
    import math
    return max(1, math.ceil(seconds)) if math.isfinite(seconds) else 60


def check_status(response, *, proxy: bool = False) -> None:
    status = response.status_code
    if status == 200:
        return
    if status == 401:
        raise MuseAuthError('Upstream session unauthorized (HTTP 401)')
    if status == 407 and proxy:
        raise MuseProxyError('Account proxy authentication failed (HTTP 407)')
    raise UpstreamHTTPError(status, retry_seconds(response.headers.get('Retry-After')) if status == 429 else None)
