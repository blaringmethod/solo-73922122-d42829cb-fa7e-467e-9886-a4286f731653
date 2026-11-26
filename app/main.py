"""FastAPI 入口: 接线规划 + 单进程试音。

/plan     一次性给出接线方案;
/soundcheck/*  本场试音: 固定原声与译席, 提交完整实接表、换线、领单回报、查询可交付语种。
"""
from __future__ import annotations

from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Response

from .models import (
    PlanRequest,
    SoundcheckStartRequest,
    SwapConnectionsRequest,
    TicketResultRequest,
)
from .soundcheck import SoundcheckError, service
from .solver import LockConflictError, Problem, BoothSpec, solve

app = FastAPI(
    title="同传接线规划与试音",
    version="1.1.0",
    description=(
        "会议试音用: 按原声语种、现有接线和锁定监听源, 算出各译席应接的信号; "
        "并提供单进程试音会话: 提交完整实接表(每条记录线号)、领试音单、凭单回报通过/失败, "
        "只有本席与沿途上游都已通过, 该席输出语种才列入可交付清单。"
        "试音状态保存在本进程内存, 必须单进程(单 worker、单实例)运行。"
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/plan")
def make_plan(req: PlanRequest) -> dict:
    problem = Problem(
        floor_language=req.floor_language,
        booths=tuple(BoothSpec(b.id, b.output_language, frozenset(b.understands)) for b in req.booths),
        existing={c.booth: c.source for c in req.existing},
        locks={c.booth: c.source for c in req.locks},
    )
    try:
        plan = solve(problem)
    except LockConflictError as exc:
        # 锁定无法同时满足: 只报冲突, 不出方案
        raise HTTPException(
            status_code=409,
            detail={
                "status": "conflict",
                "message": "锁定监听源无法同时满足, 未生成方案",
                "conflicts": [asdict(c) for c in exc.conflicts],
            },
        ) from exc

    assignments = [asdict(a) for a in plan.assignments]
    return {
        "status": "ok",
        "floor_language": req.floor_language,
        "assignments": assignments,
        "supplied_languages": list(plan.supplied_languages),
        "unsupplied_languages": list(plan.unsupplied_languages),
        "kept_connections": [{"booth": b, "source": s} for b, s in plan.kept_connections],
        "removed_connections": [{"booth": b, "previous_source": s} for b, s in plan.removed_connections],
        "summary": {
            "booths": len(req.booths),
            "supplied": len(plan.supplied_languages),
            "unsupplied": len(plan.unsupplied_languages),
            "kept": len(plan.kept_connections),
            "removed": len(plan.removed_connections),
        },
    }


# --------------------------------------------------------------------------- #
# 单进程试音
# --------------------------------------------------------------------------- #
def _call(fn, *args):
    try:
        return fn(*args)
    except SoundcheckError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc


@app.post("/soundcheck/start", status_code=201)
def start_soundcheck(req: SoundcheckStartRequest) -> dict:
    """开始试音: 固定本场原声与译席, 提交完整实接表; 为每个已接线译席发单。"""
    return _call(service.start, req.floor_language, req.booths, req.connections)


@app.post("/soundcheck/swap")
def swap_connections(req: SwapConnectionsRequest) -> dict:
    """换线: 提交完整实接表; 被拒(409)时原线路与试音状态保持不变。"""
    return _call(service.swap, req.connections)


@app.get("/soundcheck/status")
def soundcheck_status() -> dict:
    """查询各席状态(未接线/待测/通过/失败)与可交付语种。"""
    return _call(service.status)


@app.get("/soundcheck/tickets/{ticket_id}")
def get_ticket(ticket_id: str) -> dict:
    return _call(service.get_ticket, ticket_id)


@app.post("/soundcheck/tickets/{ticket_id}/result")
def report_ticket_result(ticket_id: str, req: TicketResultRequest) -> dict:
    """凭单回报通过/失败; 已作废或被替换的旧单会被拒绝。"""
    if req.ticket_id is not None and req.ticket_id != ticket_id:
        raise HTTPException(
            status_code=422,
            detail={"status": "invalid", "code": "ticket_id_mismatch", "message": "请求体中的试音单号与路径不一致"},
        )
    return _call(service.record_result, ticket_id, req.effective_result == "passed")


@app.post("/soundcheck/end")
def end_soundcheck() -> dict:
    """结束本场试音并清空状态(下一场可重新开始)。"""
    return service.end()


@app.delete("/soundcheck", status_code=204)
def reset_soundcheck() -> Response:
    """清空试音状态(测试/复位用)。"""
    service.reset()
    return Response(status_code=204)
