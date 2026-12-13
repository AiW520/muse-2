"""Ownership of generated files served by the gateway."""

from app.db import get_db

MANAGED_PREFIX = "m15-"


def register(filename: str, owner_id: str) -> None:
    with get_db() as conn:
        row = conn.execute(
            """INSERT INTO media_owners(filename, owner_id) VALUES(?, ?)
               ON CONFLICT(filename) DO NOTHING RETURNING owner_id""",
            (filename, owner_id),
        ).fetchone()
        if not row:
            original = conn.execute(
                "SELECT owner_id FROM media_owners WHERE filename=?", (filename,),
            ).fetchone()
            if not original or original[0] != owner_id:
                raise ValueError("媒体文件归属冲突")


def owner(filename: str) -> str | None:
    with get_db() as conn:
        row = conn.execute("SELECT owner_id FROM media_owners WHERE filename=?", (filename,)).fetchone()
    if row:
        return row[0]
    if filename.startswith(MANAGED_PREFIX):
        from app.auth_api import openai_http_error
        raise openai_http_error(404, "Media not found", code="not_found")
    return None


def authorize_reference(filename: str) -> None:
    from app.auth_api import openai_http_error
    from app.request_context import current

    identity = current.get()
    from app.config import get_settings

    if identity and identity.principal != "admin-console" and get_settings().media_auth_required:
        owner_id = owner(filename)
        if owner_id and owner_id != identity.principal:
            raise openai_http_error(404, "Reference media not found", code="not_found")
