"""Read-only FastAPI advisory endpoint (the plan's "later" backend deliverable).

    pip install -r requirements-api.txt
    python -m qcp_demo.api --port 8000 --v1-results <results> --database-url "host=... dbname=tpch ..."

POST /advise   {"sql": "...", "threshold_ms": 1000, "verify_rewrite": false}
    -> estimate (typical runtime + error band + P(>=1 s) with the untuned 0.5 point), warning, hints, optional verified rewrite
GET  /health, GET /rewrite/stats        interactive docs at /docs

Accepts SELECT/WITH only (422 otherwise). The estimate uses plain EXPLAIN and executes nothing; verify_rewrite=true additionally runs
the gated pipeline, which reads the connected database through READ ONLY transactions.
"""
from __future__ import annotations

from typing import Any

try:
    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel, ConfigDict, Field
except ImportError as exc:  # optional dependency
    raise SystemExit("FastAPI is not installed: pip install -r requirements-api.txt") from exc

from . import advisory, rewrite as rewrite_mod


class AdviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=100_000, description="A single read-only SELECT or WITH statement")
    plan: list[Any] | dict[str, Any] | None = Field(None, description="Optional plain EXPLAIN (FORMAT JSON) output; fetched from the database if connected")
    work_mem_kb: int = Field(4096, gt=0, le=1_000_000, description="work_mem of the target database, in kB (4096 or 256 were trained)")
    scale_factor: float = Field(1.0, gt=0, le=1000, description="TPC-H scale factor of the target database (0.1 or 1 were trained)")
    threshold_ms: float = Field(1000.0, gt=0, description="Estimates at or above this are reported as SLOW")
    verify_rewrite: bool = Field(False, description="Run the gated rewrite pipeline (executes read-only on the connected database)")


def create_api(app) -> FastAPI:
    api = FastAPI(title="Query Cost Predictor: advisory endpoint", version="1.0.0",
                  description="Read-only advice on a SQL query: estimated runtime with an error band, a warning, and optionally a verified rewrite.")

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "v1_models": app.v1 is not None, "database": app.live is not None, "llm": rewrite_mod.provider_status()["available"]}

    @api.post("/advise")
    def advise(req: AdviseRequest) -> dict[str, Any]:
        try:
            return advisory.advise(app, req.sql, work_mem_kb=req.work_mem_kb, scale_factor=req.scale_factor, threshold_ms=req.threshold_ms,
                                   verify_rewrite=req.verify_rewrite, plan=req.plan)
        except advisory.AdviceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message)

    @api.get("/rewrite/stats")
    def rewrite_stats() -> dict[str, Any]:
        return app.attempts.stats()

    return api


def main() -> None:
    from .server import build_app, make_parser
    a = make_parser("Query Cost Predictor advisory API (FastAPI)", default_port=8000).parse_args()
    app = build_app(a)
    import uvicorn
    uvicorn.run(create_api(app), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
