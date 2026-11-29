"""Request admission and input validation shared by the browser server and the FastAPI endpoint.

Binding to 127.0.0.1 is only a default, not an authorization policy, and a browser will happily send a "simple" cross-origin POST to a loopback
service, so every privileged request (anything that can reach the database or the LLM provider) must pass ALL of these before any work starts:
  * Host header is one of the expected loopback names (blocks DNS rebinding);
  * Content-Type is application/json (a cross-origin form/text POST is not);
  * Origin, when the browser sends one, equals this server's own origin;
  * a per-process secret token, handed only to pages this server itself serves, is present (a cross-origin page cannot read it).
Binding to anything but loopback needs an explicit --allow-remote, and the token requirement still applies.
Input is validated into plain, bounded, finite values before use.
"""
from __future__ import annotations

import hmac
import json
import math
from typing import Any

MAX_BODY = 256 * 1024
MAX_SQL = 100_000
MAX_PLAN_CHARS = 200_000
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
WORK_MEM_EXEC_KB = (64, 1_048_576)


class RequestRejected(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


def hostname(header: str | None) -> str:
    h = (header or "").strip().lower()
    if h.startswith("["):  # [::1]:port
        return h[1:].split("]", 1)[0]
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def check_host(header: str | None, allowed: set[str]) -> None:
    if hostname(header) not in allowed:
        raise RequestRejected(403, "Host not allowed")


def check_privileged(host: str | None, origin: str | None, content_type: str | None, token: str | None, expected_token: str, allowed_hosts: set[str]) -> None:
    check_host(host, allowed_hosts)
    if (content_type or "").split(";")[0].strip().lower() != "application/json":
        raise RequestRejected(415, "Content-Type must be application/json")
    if origin is not None and origin not in (f"http://{host}", f"https://{host}"):
        raise RequestRejected(403, "Cross-origin request refused")
    if not token or not hmac.compare_digest(token.encode(), expected_token.encode()):
        raise RequestRejected(403, "Missing or invalid session token")


def check_bind(host: str, allow_remote: bool) -> None:
    if hostname(host) not in LOOPBACK and not allow_remote:
        raise SystemExit(f"Refusing to bind to '{host}': this service can read your database and call your LLM provider. "
                         "Use 127.0.0.1, or pass --allow-remote to accept the risk (the session token is still required).")


def read_json_object(content_length: str | None, read, max_bytes: int = MAX_BODY) -> dict[str, Any]:
    if content_length is None:
        raise RequestRejected(411, "Content-Length required")
    try:
        n = int(content_length)
    except ValueError:
        raise RequestRejected(400, "Invalid Content-Length") from None
    if n < 0:
        raise RequestRejected(400, "Invalid Content-Length")
    if n > max_bytes:
        raise RequestRejected(413, "Request too large")
    raw = read(n)
    if len(raw) != n:
        raise RequestRejected(400, "Incomplete request body")

    def refuse(_c):
        raise ValueError("non-finite number")
    try:
        obj = json.loads(raw or b"{}", parse_constant=refuse)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RequestRejected(400, f"Invalid JSON: {exc}") from None
    if not isinstance(obj, dict):
        raise RequestRejected(400, "The request body must be a JSON object")
    return obj


def text(obj: dict, key: str, *, required: bool = True, default: str = "", limit: int = MAX_SQL) -> str:
    v = obj.get(key, default)
    if v is None and not required:
        return default
    if not isinstance(v, str):
        raise RequestRejected(400, f"'{key}' must be a string")
    if required and not v.strip():
        raise RequestRejected(400, f"'{key}' must not be empty")
    if len(v) > limit:
        raise RequestRejected(413, f"'{key}' is too long")
    return v


def number(obj: dict, key: str, default: float, lo: float, hi: float) -> float:
    v = obj.get(key, default)
    if v is None:
        v = default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise RequestRejected(400, f"'{key}' must be a finite number")
    if not lo <= v <= hi:
        raise RequestRejected(400, f"'{key}' must be between {lo:g} and {hi:g}")
    return float(v)


def exec_work_mem(obj: dict, key: str = "work_mem_kb", default: int = 4096) -> int:
    """work_mem used when queries are actually executed: an integer inside a safe range (prediction-only inputs may extrapolate; execution may not)."""
    v = number(obj, key, default, *WORK_MEM_EXEC_KB)
    if v != int(v):
        raise RequestRejected(400, f"'{key}' must be a whole number of kB")
    return int(v)


def flag(obj: dict, key: str) -> bool:
    v = obj.get(key, False)
    if not isinstance(v, bool):
        raise RequestRejected(400, f"'{key}' must be true or false")
    return v


def plan_field(obj: dict, key: str = "plan") -> Any:
    v = obj.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, str):
        if len(v) > MAX_PLAN_CHARS:
            raise RequestRejected(413, "plan is too large")
        if not v.strip():
            return None
        try:
            v = json.loads(v)
        except ValueError as exc:
            raise RequestRejected(400, f"EXPLAIN plan is not valid JSON: {exc}") from None
    if not isinstance(v, (dict, list)):
        raise RequestRejected(400, "plan must be the JSON output of EXPLAIN (FORMAT JSON)")
    return v
