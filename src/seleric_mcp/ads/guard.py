"""Write guard (D-239): the single gate every outbound ads platform request
passes. A mutating request (anything but GET) is refused unless it runs inside
``permit(action_id)``, which only ``AdsGateway.execute`` opens after policy +
approval. In dry-run the request is recorded and a stub response returned
instead of being sent.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


class WriteBlocked(Exception):
    pass


@dataclass
class Permit:
    action_id: str
    dry_run: bool
    captured: list[dict] = field(default_factory=list)


_permit: ContextVar[Permit | None] = ContextVar("ads_write_permit", default=None)


@contextmanager
def permit(action_id: str, dry_run: bool = False):
    p = Permit(action_id, dry_run)
    token = _permit.set(p)
    try:
        yield p
    finally:
        _permit.reset(token)


def check(method: str, url: str, params: dict | None = None) -> dict | None:
    """Call before sending. Returns None to send for real, or a stub response
    dict for dry-run. Raises WriteBlocked for a write without a permit."""
    override = str((params or {}).get("method") or "GET").upper()  # Graph honours ?method=POST on a GET
    if method.upper() == "GET" and override == "GET":
        return None
    p = _permit.get()
    if p is None:
        raise WriteBlocked(f"{method} {url} refused: ads writes must go through policy + approval.")
    if p.dry_run:
        safe = {k: v for k, v in (params or {}).items() if k not in ("access_token", "appsecret_proof")}
        p.captured.append({"method": method.upper(), "url": url, "params": safe})
        return {"id": f"dry-run-{len(p.captured)}", "success": True, "dry_run": True}
    return None
