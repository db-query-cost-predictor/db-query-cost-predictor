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

import os
from typing import Any

try:
    from fastapi import Depends, FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, ConfigDict, Field
except ImportError as exc:  # optional dependency
    raise SystemExit("FastAPI is not installed: pip install -r requirements-api.txt") from exc

import hmac

from . import advisory, rewrite as rewrite_mod, security


class AdviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=100_000, description="A single read-only SELECT or WITH statement")
    plan: list[Any] | dict[str, Any] | None = Field(None, description="Optional plain EXPLAIN (FORMAT JSON) output; fetched from the database if connected")
    work_mem_kb: int = Field(4096, gt=0, le=1_000_000, description="work_mem of the target database, in kB (4096 or 256 were trained)")
    scale_factor: float = Field(1.0, gt=0, le=1000, description="TPC-H scale factor of the target database (0.1 or 1 were trained)")
    threshold_ms: float = Field(1000.0, gt=0, description="Estimates at or above this are reported as SLOW")
    verify_rewrite: bool = Field(False, description="Run the gated rewrite pipeline (executes read-only on the connected database)")


def create_api(app, token: str | None = None) -> FastAPI:
    """Privileged routes need the X-QCP-Token header (the token is printed at start-up, or set QCP_API_TOKEN), a loopback Host, and a bounded JSON body."""
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    expected = token or os.environ.get("QCP_API_TOKEN") or app.token
    api = FastAPI(title="Query Cost Predictor: advisory endpoint", version="1.0.0",
                  description="Read-only advice on a SQL query: estimated runtime with an error band, a warning, and optionally a verified rewrite. "
                              "Send the session token in the X-QCP-Token header.")
    api.state.token = expected
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(app.allowed_hosts))

    @api.middleware("http")
    async def bounded_body(request: Request, call_next):
        n = request.headers.get("content-length")
        if n is not None and (not n.isdigit() or int(n) > security.MAX_BODY):
            return JSONResponse({"detail": "Request too large or invalid Content-Length"}, status_code=413)
        return await call_next(request)

    from fastapi.exceptions import RequestValidationError

    @api.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        # Report where and why, never echo the submitted values (they may be non-finite or huge and cannot always be encoded).
        items = [{"loc": [str(x) for x in e.get("loc", ())], "msg": str(e.get("msg", "invalid"))} for e in exc.errors()]
        return JSONResponse({"detail": items}, status_code=422)

    def require_token(x_qcp_token: str | None = Header(default=None)) -> None:
        if not x_qcp_token or not hmac.compare_digest(x_qcp_token.encode(), expected.encode()):
            raise HTTPException(status_code=403, detail="Missing or invalid X-QCP-Token")

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "v1_models": app.v1 is not None, "database": app.live is not None, "llm": rewrite_mod.provider_status()["available"]}

    @api.post("/advise")
    def advise(req: AdviseRequest, _: None = Depends(require_token)) -> dict[str, Any]:
        try:
            return advisory.advise(app, req.sql, work_mem_kb=req.work_mem_kb, scale_factor=req.scale_factor, threshold_ms=req.threshold_ms,
                                   verify_rewrite=req.verify_rewrite, plan=req.plan)
        except advisory.AdviceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message)

    @api.get("/rewrite/stats")
    def rewrite_stats(_: None = Depends(require_token)) -> dict[str, Any]:
        return app.attempts.stats()

    return api


def main() -> None:
    from .server import build_app, make_parser
    a = make_parser("Query Cost Predictor advisory API (FastAPI)", default_port=8001).parse_args()
    app = build_app(a)
    api = create_api(app)
    import uvicorn
    print(f"Advisory API: http://{a.host}:{a.port}/docs   send the header  X-QCP-Token: {api.state.token}")
    uvicorn.run(api, host=a.host, port=a.port, log_level="warning", timeout_keep_alive=5)


if __name__ == "__main__":
    main()
