from __future__ import annotations

from fastapi import APIRouter, Header, Query

from backend.audit import service as audit_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/events")
def list_events(
    resource_key: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    return {"items": audit_svc.list_events(resource_key=resource_key, limit=limit)}
