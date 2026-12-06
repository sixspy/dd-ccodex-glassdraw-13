from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from backend.anneal import cooling as cooling_svc
from backend.anneal import service as anneal_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/anneal", tags=["anneal"])


class SegmentBody(BaseModel):
    segment_no: int = Field(ge=1, le=20)
    hold_minutes: int = Field(ge=1, le=600)
    setpoint_celsius: float
    cool_rate_c_per_min: float = Field(gt=0, le=5)
    segment_status: str = "pending"
    fan_feedback_ok: int = 1


class CoolingClaimBody(BaseModel):
    request_no: str = Field(min_length=4, max_length=64)
    seat_code: str = Field(default="C2", min_length=1, max_length=16)
    run_id: int = Field(ge=1)
    applicant: str | None = None


class CoolingReleaseBody(BaseModel):
    request_no: str | None = None


@router.get("/curves")
def curves(limit: int = 100, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": anneal_svc.list_all_curves(limit)}


@router.get("/runs/{run_id}/curves")
def run_curves(run_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": anneal_svc.list_curves_for_run(run_id)}


@router.put("/runs/{run_id}/segments")
def put_segment(run_id: int, body: SegmentBody, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return anneal_svc.upsert_segment(run_id, body.segment_no, body.model_dump())


@router.post("/runs/{run_id}/segments/{segment_no}/activate")
def activate(run_id: int, segment_no: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    result = anneal_svc.activate_next_segment(run_id, segment_no)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or result.get("cuts"))
    return result


@router.post("/segments/{segment_id}/kiln-log")
def kiln_log(segment_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    result = anneal_svc.commit_segment_to_kiln_log(segment_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or result.get("cuts"))
    return result


@router.get("/stats")
def stats(authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return anneal_svc.curve_dashboard()


# ---------------------------------------------------------------------------
# glassdraw-13：段间冷却座位 C2 争抢（独立于窑位占用牌 /mutex/slot）
# ---------------------------------------------------------------------------


@router.get("/cooling/state")
def cooling_state(
    seat_code: str | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    return cooling_svc.list_cooling_state(seat_code)


@router.post("/cooling/claims")
def cooling_claim(body: CoolingClaimBody, authorization: str | None = Header(default=None)) -> dict:
    """甲写法：冷却座位落账与互斥令牌同事务；冲突申请 409 提交失败。"""
    session = _require_session(authorization)
    result = cooling_svc.claim_cooling_seat(
        request_no=body.request_no,
        seat_code=body.seat_code,
        run_id=body.run_id,
        applicant=body.applicant or session["username"],
        lane_mode="jia",
    )
    if not result.get("ok"):
        code = result.get("code")
        status_code = 409 if code == cooling_svc.CODE_CONFLICT else 400
        raise HTTPException(status_code=status_code, detail=result)
    return result


@router.post("/cooling/shadow-claims")
def cooling_shadow_claim(body: CoolingClaimBody, authorization: str | None = Header(default=None)) -> dict:
    """乙写法：落选申请只进影子候冷匣；座位栏升正前只认胜出一路。"""
    session = _require_session(authorization)
    result = cooling_svc.shadow_claim_cooling_seat(
        request_no=body.request_no,
        seat_code=body.seat_code,
        run_id=body.run_id,
        applicant=body.applicant or session["username"],
    )
    if not result.get("ok"):
        code = result.get("code")
        status_code = 404 if code in (cooling_svc.CODE_NOT_FOUND, cooling_svc.CODE_RUN_NOT_FOUND) else 400
        raise HTTPException(status_code=status_code, detail=result)
    return result


@router.post("/cooling/shadow/{queue_id}/promote")
def cooling_promote_shadow(queue_id: int, authorization: str | None = Header(default=None)) -> dict:
    """确认后原子升正（仍走唯一冷却占位写路径）。"""
    _require_session(authorization)
    result = cooling_svc.promote_shadow(queue_id)
    if not result.get("ok"):
        code = result.get("code")
        if code == cooling_svc.CODE_BUSY or code == cooling_svc.CODE_SHADOW_NOT_WAITING:
            status_code = 409
        elif code in (cooling_svc.CODE_SHADOW_NOT_FOUND, cooling_svc.CODE_NOT_FOUND):
            status_code = 404
        else:
            status_code = 400
        raise HTTPException(status_code=status_code, detail=result)
    return result


@router.post("/cooling/seats/{seat_code}/release")
def cooling_release_seat(
    seat_code: str,
    body: CoolingReleaseBody | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    _require_session(authorization)
    result = cooling_svc.release_cooling_seat(seat_code, request_no=(body.request_no if body else None))
    if not result.get("ok"):
        code = result.get("code")
        status_code = 404 if code == cooling_svc.CODE_NOT_FOUND else 409
        raise HTTPException(status_code=status_code, detail=result)
    return result