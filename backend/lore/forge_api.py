"""Lore for Jira (Atlassian Codegeist 2026): the routes the Forge app `lore-forge` calls.

    POST /forge/installed   avi:forge:installed:app / upgraded:app: record the install (by cloudId)
    POST /a2a               the Rovo agent connector (A2A 1.0, JSON-RPC 2.0): SendMessage, GetTask, CancelTask

Every request carries a Forge Invocation Token (FIT) in Authorization: Bearer. It is verified against
Atlassian's JWKS (RS256, iss forge/invocation-token, aud = FORGE_APP_ID) before anything else runs;
everything stored is keyed by the FIT's cloudId. The app system token (x-forge-oauth-system) is used
only to call Jira at the FIT's app.tenantApiBaseUrl, read fresh on every request; neither is logged
or written to disk.

Jira keeps agent task messages private to the invoking user, so the visible answer is a comment Lore
posts on the work item itself (POST /rest/api/3/issue/{key}/comment, as the app).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from lore.config import CACHE_DIR, get_settings

log = logging.getLogger("uvicorn.error").getChild("forge")

JWKS_URL = "https://forge.cdn.prod.atlassian-dev.net/.well-known/jwks.json"
FIT_ISSUER = "forge/invocation-token"
INSTALLS_FILE = CACHE_DIR / "forge" / "installs.json"

ACTIVE = {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}
TERMINAL = {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"}

router = APIRouter(tags=["forge"])


# ------------------------------------------------------------------ FIT

class FitError(Exception):
    pass


_jwks: jwt.PyJWKClient | None = None


def _jwks_client() -> jwt.PyJWKClient:
    global _jwks
    if _jwks is None:
        _jwks = jwt.PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600, timeout=10)
    return _jwks


@dataclass
class Fit:
    cloud_id: str
    api_base_url: str
    app_id: str
    claims: dict[str, Any]


def parse_fit(claims: dict[str, Any], app_id: str) -> Fit:
    """The parts of a verified FIT that Lore uses; FitError when one is missing or unsupported."""
    app = claims.get("app") or {}
    if app.get("id") != app_id:
        raise FitError("app.id does not match")
    ctx = claims.get("context") or {}
    if ctx.get("icLabel") or app.get("icLabel"):
        raise FitError("Isolated Cloud is not supported")
    cloud_id = ctx.get("cloudId") or next(
        (c.get("cloudId") for c in (app.get("installation") or {}).get("contexts") or [] if c.get("cloudId")), None)
    if not cloud_id:
        raise FitError("no cloudId")
    base = app.get("tenantApiBaseUrl") or ""
    if not base.startswith("https://"):
        raise FitError("no tenantApiBaseUrl")
    return Fit(cloud_id=cloud_id, api_base_url=base.rstrip("/"), app_id=app_id, claims=claims)


def verify_fit(authorization: str | None, *, key_for: Callable[[str], Any] | None = None) -> Fit:
    """Verify the Bearer FIT: signature (Atlassian JWKS), exp, iss, aud = FORGE_APP_ID."""
    app_id = get_settings().forge_app_id
    if not app_id:
        raise FitError("FORGE_APP_ID is not set")
    if not authorization or not authorization.startswith("Bearer "):
        raise FitError("no bearer token")
    token = authorization[len("Bearer "):].strip()
    try:
        key = key_for(token) if key_for else _jwks_client().get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=app_id, issuer=FIT_ISSUER,
                            options={"require": ["exp", "iss", "aud"]}, leeway=30)
    except (jwt.PyJWTError, ValueError) as e:
        raise FitError(f"invalid FIT: {type(e).__name__}") from e
    return parse_fit(claims, app_id)


def _fit_or_401(request: Request) -> Fit:
    try:
        return verify_fit(request.headers.get("authorization"), key_for=getattr(request.app.state, "fit_key_for", None))
    except FitError as e:
        log.warning("forge: refused request to %s: %s", request.url.path, e)
        raise HTTPException(401, "invalid Forge invocation token") from e


# ------------------------------------------------------------------ installs

_installs_lock = threading.Lock()


def record_install(cloud_id: str, event: str) -> None:
    with _installs_lock:
        INSTALLS_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(INSTALLS_FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        rec = data.setdefault(cloud_id, {"first_seen": _now()})
        rec.update(last_event=event, last_seen=_now())
        tmp = INSTALLS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(INSTALLS_FILE)


@router.post("/forge/installed", status_code=204, summary="Forge lifecycle event: app installed or upgraded")
async def forge_installed(request: Request) -> Response:
    fit = _fit_or_401(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    event = str((body or {}).get("eventType") or "unknown")[:80]
    record_install(fit.cloud_id, event)
    log.info("forge: %s for site %s", event, fit.cloud_id)
    return Response(status_code=204)


# ------------------------------------------------------------------ tasks

@dataclass
class Task:
    id: str
    context_id: str
    cloud_id: str
    state: str
    text: str
    timestamp: str = ""
    job: asyncio.Task | None = field(default=None, repr=False)

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "message": {"role": "ROLE_AGENT", "parts": [{"text": self.text}], "messageId": str(uuid.uuid4()),
                        "taskId": self.id, "contextId": self.context_id},
            "timestamp": self.timestamp,
        }

    def as_result(self) -> dict[str, Any]:
        return {"id": self.id, "contextId": self.context_id, "status": self.status()}

    def set(self, state: str, text: str) -> None:
        if self.state in TERMINAL:
            return
        self.state, self.text, self.timestamp = state, text, _now()


TASKS: dict[tuple[str, str], Task] = {}
MAX_TASKS = 2000


def _remember(task: Task) -> None:
    if len(TASKS) >= MAX_TASKS:  # oldest first (dict order); active ones are kept
        for k in [k for k, t in TASKS.items() if t.state in TERMINAL][: MAX_TASKS // 4]:
            TASKS.pop(k, None)
    TASKS[(task.cloud_id, task.id)] = task


@dataclass
class Invocation:
    invocation_type: str
    issue_id: str
    issue_key: str
    summary: str
    description: str
    comment_id: str | None
    comment_body: str | None
    text: str


def parse_message(params: dict[str, Any]) -> Invocation:
    """The work item and how Lore was invoked, from SendMessage params.message.parts."""
    msg = (params or {}).get("message") or {}
    parts = msg.get("parts") or []
    text = "\n".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
    data: dict[str, Any] = {}
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("data"), dict):
            data = p["data"]
            break
    issue = data.get("issue") or {}
    fields = issue.get("fields") or {}
    comment = data.get("comment") or {}
    return Invocation(
        invocation_type=str(data.get("invocationType") or "CHAT"),
        issue_id=str(issue.get("id") or ""),
        issue_key=str(fields.get("key") or issue.get("key") or ""),
        summary=str(fields.get("summary") or ""),
        description=fields.get("description") if isinstance(fields.get("description"), str) else "",
        comment_id=str(comment["id"]) if comment.get("id") else None,
        comment_body=comment.get("body") if isinstance(comment.get("body"), str) else None,
        text=text,
    )


# ------------------------------------------------------------------ Jira

def adf(*paragraphs: list[dict[str, Any]]) -> dict[str, Any]:
    """An Atlassian Document Format doc, one paragraph per list of inline nodes."""
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": p} for p in paragraphs]}


def t(text: str, *, strong: bool = False, href: str | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    marks = ([{"type": "strong"}] if strong else []) + ([{"type": "link", "attrs": {"href": href}}] if href else [])
    if marks:
        node["marks"] = marks
    return node


async def post_comment(base_url: str, token: str, issue: str, body: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{base_url}/rest/api/3/issue/{issue}/comment",
                              headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                       "Content-Type": "application/json"},
                              json={"body": body})
    if r.status_code >= 300:
        raise RuntimeError(f"Jira comment failed: HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


# The work a task does; tests swap it. Returns the task's final message.
Handler = Callable[[Fit, str, Invocation], Awaitable[str]]


async def stub_answer(fit: Fit, token: str, inv: Invocation) -> str:
    """Phase 1: confirm the round trip with a comment on the work item."""
    target = inv.issue_key or inv.issue_id
    await post_comment(fit.api_base_url, token, target, adf(
        [t("Lore received "), t(inv.issue_key or inv.issue_id, strong=True), t(f": {inv.summary}")],
        [t(f"Invoked by {inv.invocation_type.lower().replace('_', ' ')}. The full answer (earlier decision, "
           "who knows this code, what else moves) is coming soon.")],
    ))
    return f"Commented on {target}."


async def _run(task: Task, fit: Fit, token: str, inv: Invocation, handler: Handler) -> None:
    try:
        task.set("TASK_STATE_COMPLETED", await handler(fit, token, inv))
    except asyncio.CancelledError:
        task.set("TASK_STATE_CANCELED", "Canceled.")
        raise
    except Exception as e:  # noqa: BLE001 - the task reports it; the error text never holds a token
        log.warning("forge: task %s on %s failed: %s", task.id, fit.cloud_id, e)
        task.set("TASK_STATE_FAILED", "Lore could not finish this one. Try assigning it again in a minute.")


# ------------------------------------------------------------------ JSON-RPC

def _rpc_error(rid: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}, status_code=status)


def _rpc_result(rid: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})


@router.post("/a2a", summary="Rovo agent connector (A2A 1.0 JSON-RPC): SendMessage, GetTask, CancelTask")
async def a2a(request: Request) -> JSONResponse:
    fit = _fit_or_401(request)
    try:
        req = json.loads(await request.body())
    except ValueError:
        return _rpc_error(None, -32700, "Parse error")
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return _rpc_error(req.get("id") if isinstance(req, dict) else None, -32600, "Invalid Request")
    rid, method, params = req.get("id"), req["method"], req.get("params") or {}

    if method == "SendMessage":
        token = request.headers.get("x-forge-oauth-system")
        if not token:
            return _rpc_error(rid, -32603, "no app system token on the request")
        inv = parse_message(params)
        task = Task(id=str(uuid.uuid4()), context_id=str(uuid.uuid4()), cloud_id=fit.cloud_id,
                    state="TASK_STATE_WORKING", text="Lore is tracing this work item through the history.",
                    timestamp=_now())
        if not (inv.issue_key or inv.issue_id):
            task.set("TASK_STATE_COMPLETED", "Assign Lore a Jira work item, or @mention it in a comment, and it "
                     "will comment with the earlier decision, who knows the code and what else moves.")
        else:
            handler: Handler = getattr(request.app.state, "forge_handler", None) or stub_answer
            task.job = asyncio.create_task(_run(task, fit, token, inv, handler))
        _remember(task)
        log.info("forge: %s %s on %s -> task %s", inv.invocation_type, inv.issue_key or "-", fit.cloud_id, task.id)
        return _rpc_result(rid, {"task": task.as_result()})

    if method in ("GetTask", "CancelTask"):
        task = TASKS.get((fit.cloud_id, str(params.get("id") or "")))
        if task is None:
            return _rpc_error(rid, -32001, "Task not found")
        if method == "CancelTask":
            if task.state in TERMINAL:
                return _rpc_error(rid, -32002, "Task cannot be canceled")
            if task.job:
                task.job.cancel()
            task.set("TASK_STATE_CANCELED", "Canceled.")
        return _rpc_result(rid, task.as_result())

    return _rpc_error(rid, -32601, "Method not found")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


__all__ = ["router", "verify_fit", "parse_fit", "parse_message", "FitError", "TASKS", "time"]
