"""Immutable generation identity, copied into jobs before leaving the request."""
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib


@dataclass(frozen=True)
class Identity:
    principal: str
    model: str


current: ContextVar[Identity | None] = ContextVar('generation_identity', default=None)


def principal(request):
    kind = getattr(request.state, 'key_kind', '')
    if kind == 'console': return 'admin-console'
    kid = getattr(request.state, 'key_id', None)
    if kid is not None: return 'key:'+str(kid)
    token = getattr(request.state, 'api_key', '')
    return 'env:'+hashlib.sha256(token.encode()).hexdigest() if token else 'admin-console'
