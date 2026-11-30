"""HTTP 接口（FastAPI）。

所有改变状态的请求在 Service 的全局锁内按到达次序串行生效，
SQLite 提供重启后的持久化与原指令编号。
"""
from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .models import (
    AdmitRequest,
    LevelOpRequest,
    MoveOpRequest,
    ReceiptRequest,
    RegisterRequest,
    ShiftSetupRequest,
)
from .service import Conflict, NotFound, Service
from .storage import Store


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("LOCK_DB_PATH", "data/locks.db")
    app = FastAPI(title="梯级船闸值班服务", version="1.0.0")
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
        return service.register(req.endpoint, req.name)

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
    def receipt(op_id: int, req: ReceiptRequest):
        return service.receipt(op_id, req.result)

    return app


app = create_app()
