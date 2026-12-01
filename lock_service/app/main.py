"""HTTP 接口（FastAPI）。

所有改变状态的请求在 Service 的全局锁内按到达次序串行生效，
SQLite 提供重启后的持久化与原指令编号。结算（回执记账、更正、账单）
与对应的操作生效在同一事务内提交，重启后可继续核对与重试。

启用分闸值守的班次通过 X-Operator 请求头传入演练环境已确认的调用人
身份；值守相关接口与该班次的回执均要求该身份。
"""
from __future__ import annotations

import os
from typing import Optional

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .models import (
    AdmitRequest,
    BillCreateRequest,
    CorrectionRequest,
    DutyRequestCreate,
    DUTY_HEADER,
    HandoverCreateRequest,
    LevelOpRequest,
    MoveOpRequest,
    ReceiptRequest,
    RegisterRequest,
    ShiftSetupRequest,
)
from .service import Conflict, Forbidden, NotFound, Service, Unauthorized
from .storage import Store


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("LOCK_DB_PATH", "data/locks.db")
    app = FastAPI(title="梯级船闸值班服务", version="1.2.0")
    store = Store(db_path)
    service = Service(store)
    app.state.store = store
    app.state.service = service

    @app.exception_handler(Conflict)
    async def conflict_handler(_: Request, exc: Conflict):
        return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.exception_handler(NotFound)
    async def not_found_handler(_: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.exception_handler(Unauthorized)
    async def unauthorized_handler(_: Request, exc: Unauthorized):
        return JSONResponse(status_code=401, content={"error": str(exc)})

    @app.exception_handler(Forbidden)
    async def forbidden_handler(_: Request, exc: Forbidden):
        return JSONResponse(status_code=403, content={"error": str(exc)})

    @app.post("/shift/setup")
    def setup(req: ShiftSetupRequest):
        n = req.chamber_count
        if len(req.initial_levels) != n:
            return JSONResponse(status_code=422, content={
                "error": "initial_levels length must equal chamber_count"})
        if len(req.costs) != n or len(req.recovers) != n:
            return JSONResponse(status_code=422, content={
                "error": "costs/recovers length must equal chamber_count"})
        if req.initial_water > req.capacity:
            return JSONResponse(status_code=422, content={
                "error": "initial_water must not exceed capacity"})
        for c, r in zip(req.costs, req.recovers):
            if r >= c:
                return JSONResponse(status_code=422, content={
                    "error": "recover must be a non-negative integer smaller "
                             "than the chamber's raise cost"})
        if req.duty_enabled:
            if not req.operators:
                return JSONResponse(status_code=422, content={
                    "error": "duty-enabled shift requires at least one "
                             "registered operator"})
            if any(not op.strip() for op in req.operators):
                return JSONResponse(status_code=422, content={
                    "error": "operator identifiers must not be blank"})
            if len(set(req.operators)) != len(req.operators):
                return JSONResponse(status_code=422, content={
                    "error": "duplicate operator identifiers"})
            if len(req.chamber_operators) != n:
                return JSONResponse(status_code=422, content={
                    "error": "chamber_operators length must equal "
                             "chamber_count"})
            unknown = set(req.chamber_operators) - set(req.operators)
            if unknown:
                return JSONResponse(status_code=422, content={
                    "error": f"chamber operators must come from operators; "
                             f"unknown={sorted(unknown)}"})
        elif req.operators or req.chamber_operators:
            return JSONResponse(status_code=422, content={
                "error": "operators/chamber_operators are only accepted when "
                         "duty_enabled is true"})
        return service.setup_shift(req.model_dump())

    @app.post("/shift/reset")
    def reset():
        service.reset_shift()
        return {"reset": True}

    @app.get("/status")
    def status():
        return service.status()

    @app.post("/boats")
    def register_boat(req: RegisterRequest):
        return service.register(req.endpoint, req.name, req.payer)

    @app.post("/admissions")
    def admit(req: AdmitRequest):
        return service.admit(req.boat_id)

    @app.post("/operations/level")
    def issue_level(req: LevelOpRequest):
        return service.issue_level(req.chamber, req.action)

    @app.post("/operations/move")
    def issue_move(req: MoveOpRequest):
        return service.issue_move(req.src, req.dst, req.boat_id)

    @app.get("/operations/{op_id}")
    def get_operation(op_id: int):
        return service.get_operation_view(op_id)

    @app.post("/operations/{op_id}/receipt")
    def receipt(op_id: int, req: ReceiptRequest,
                x_operator: Optional[str] = Header(default=None,
                                                    alias=DUTY_HEADER)):
        return service.receipt(op_id, req.result, operator=x_operator)

    # ---------------- 分闸值守 ----------------
    @app.get("/duty/status")
    def duty_status(x_operator: Optional[str] = Header(default=None,
                                                       alias=DUTY_HEADER)):
        return service.duty_status(x_operator)

    @app.post("/duty/requests")
    def create_duty_request(
        req: DutyRequestCreate,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.create_duty_request(req.model_dump(exclude_none=True),
                                           x_operator)

    @app.get("/duty/requests")
    def list_duty_requests(
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.list_duty_requests(x_operator)

    @app.get("/duty/requests/{req_id}")
    def get_duty_request(
        req_id: int,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.get_duty_request_view(req_id, x_operator)

    @app.post("/duty/requests/{req_id}/signatures")
    def sign_duty_request(
        req_id: int,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.sign_duty_request(req_id, x_operator)

    @app.post("/duty/requests/{req_id}/issue")
    def issue_duty_request(
        req_id: int,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.issue_duty_request(req_id, x_operator)

    @app.get("/duty/handovers")
    def list_handovers(
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.list_my_handovers(x_operator)

    @app.post("/duty/handovers")
    def create_handover(
        req: HandoverCreateRequest,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.create_handover(req.to_operator, req.chambers,
                                       req.transfer_op_ids, x_operator)

    @app.get("/duty/handovers/{handover_id}")
    def get_handover(
        handover_id: int,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.get_handover_view(handover_id, x_operator)

    @app.post("/duty/handovers/{handover_id}/accept")
    def accept_handover(
        handover_id: int,
        x_operator: Optional[str] = Header(default=None, alias=DUTY_HEADER),
    ):
        return service.accept_handover(handover_id, x_operator)

    # ---------------- 结算 ----------------
    @app.get("/settlement/flows")
    def list_flows(payer: Optional[str] = None,
                   unbilled: Optional[bool] = None,
                   shift_id: Optional[int] = None):
        return service.list_flows(payer=payer, unbilled=unbilled,
                                  shift_id=shift_id)

    @app.get("/settlement/bills")
    def list_bills(payer: Optional[str] = None):
        return service.list_bills(payer=payer)

    @app.post("/settlement/bills")
    def create_bill(req: BillCreateRequest):
        return service.create_bill(req.request_id, req.payer, req.entry_ids)

    @app.get("/settlement/bills/{bill_id}")
    def get_bill(bill_id: int):
        return service.get_bill(bill_id)

    @app.post("/settlement/corrections")
    def correct_raise(req: CorrectionRequest):
        return service.correct_raise(req.request_id, req.raise_op_id,
                                     req.expected_payer, req.correct_payer)

    return app


app = create_app()
