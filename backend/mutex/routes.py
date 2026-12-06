from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from backend.identity.routes import _require_session
from backend.mutex.locks import release_slot_lock, try_acquire_slot_lock

router = APIRouter(prefix="/mutex", tags=["mutex"])


class SlotLockBody(BaseModel):
    # min_length=1：冷却座位编码（如 C2）也要能到达窑位查表边界，
    # 由服务返回「窑位不存在」，而不是在入参校验层被挡成 422——
    # 这正是冷却位与窑位占用牌两条路径不得混用的边界证明。
    slot_code: str = Field(min_length=1, max_length=16)
    ttl_seconds: int = Field(default=120, ge=30, le=600)


@router.post("/slot/acquire")
def acquire_slot(body: SlotLockBody, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = try_acquire_slot_lock(body.slot_code, session["username"], body.ttl_seconds)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("reason", "占用失败"))
    return result


@router.post("/slot/release")
def release_slot(body: SlotLockBody, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = release_slot_lock(body.slot_code, session["username"])
    if not result.get("ok"):
        raise HTTPException(status_code=403, detail=result.get("reason", "释放失败"))
    return result