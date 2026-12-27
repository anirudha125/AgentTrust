"""Single-worker HTTP adapter for the shared synthetic agent workflow."""

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
import httpx
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from langchain_core.messages import AIMessage
from pydantic import UUID4, ValidationError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from api_schemas import (ChatReply, ChatRequest, EmptyRequest, ErrorResponse, EvaluationReport, Health,
                         Payment, Proposal, Receipt, SessionInfo, SessionModeRequest, TrajectoryResponse)
from conversations import ConversationError
from cli import create_groq_model
from evaluate import metrics
from model_context import ContextLimits
from refund_policy import STANDARD_REVIEW
from public_usage import MeteredTransport, UsageLedger, inference_error
from refunds import HumanRefundDecision, RefundRequest
from trajectory import record
from transactions import DEMO_MERCHANT
from web_session import EXAMPLES, WebSession


COOKIE = "agenttrust_session"
ACTION_HEADER = "X-AgentTrust-Action"
HOSTS = ("127.0.0.1", "localhost")
PORT = 8001
SESSION_SECONDS = 1800
MAX_SESSIONS = 32
MAX_CHATS = 30
MAX_ACTIVE_ACTIONS = 4
MAX_BODY_BYTES = 8192
MAX_EVENTS = 200
REPORT_PATH = Path(__file__).with_name("evaluation-report.json")
FRONTEND_PATH = Path(__file__).with_name("frontend") / "dist"


def error_data(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail=error_data(code, message))


class RequestGuard:
    def __init__(self, app: ASGIApp, *, origins: tuple[str, ...], hosts: frozenset[str], mode: str, same_origin: bool,
                 require_tls: bool):
        self.app, self.origins, self.hosts, self.mode = app, origins, hosts, mode
        self.same_origin = same_origin
        self.require_tls = require_tls

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        origin = headers.get("origin")
        failure = None
        if self.require_tls and scope.get("scheme") != "https":
            failure = (403, "https_required", "This workspace requires HTTPS.")
        elif host not in self.hosts:
            failure = (400, "invalid_host", "Use the configured API address.")
        elif self.mode == "live" and (scope.get("client") or ("",))[0] not in {"127.0.0.1", "::1"}:
            failure = (403, "local_only", "Live mode requires a loopback connection.")
        elif origin is not None and (origin not in self.origins or (self.same_origin and origin != f"{scope['scheme']}://{host}")):
            failure = (403, "origin_denied", "This browser origin is not allowed.")

        body = bytearray()
        if not failure and scope["method"] == "POST":
            if headers.get(ACTION_HEADER) != "1":
                failure = (403, "action_header_required", "Send the explicit action header.")
            else:
                try:
                    async with asyncio.timeout(5):
                        while True:
                            chunk = await receive()
                            if chunk["type"] == "http.disconnect":
                                return
                            if len(body) + len(chunk["body"]) > MAX_BODY_BYTES:
                                failure = (413, "body_too_large", "Request body exceeds the byte limit.")
                                break
                            body.extend(chunk["body"])
                            if not chunk.get("more_body", False):
                                break
                except TimeoutError:
                    failure = (408, "body_timeout", "Request body took too long to arrive.")
                if not failure and body and headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
                    failure = (415, "json_required", "Send a JSON request body.")

        async def no_cache(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"cache-control", b"no-store")]
            await send(message)

        if failure:
            status, code, message = failure
            await JSONResponse(error_data(code, message), status_code=status)(scope, receive, no_cache)
            return

        delivered = False

        async def replay_body():
            nonlocal delivered
            if scope["method"] == "POST" and not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay_body, no_cache)


@dataclass
class BrowserSession:
    workspace: WebSession
    expires_at: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    chats: dict[UUID4, tuple[str, ChatReply | None]] = field(default_factory=dict)
    peer: str = ""
    guided: bool = False


@dataclass(frozen=True)
class PublicLive:
    api_key: str = field(repr=False)
    usage: UsageLedger
    stop_file: Path

    def enabled(self) -> bool:
        try:
            self.stop_file.lstat()
        except FileNotFoundError:
            return self.stop_file.parent.is_dir()
        except OSError:
            pass
        return False


def session_origin(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme not in {"http", "https"} or url.hostname not in HOSTS or url.username is not None
            or url.port is None or value != f"{url.scheme}://{url.hostname}:{url.port}"):
        raise ValueError("API origins must be exact localhost or 127.0.0.1 origins with explicit ports.")
    return value


def proposal_data(request: RefundRequest) -> dict:
    fields = asdict(request.proposal)
    fields.pop("conversation_id")
    return {**fields, "policy": request.policy.as_dict() if request.policy else None}


def receipt_data(request: RefundRequest) -> Receipt:
    return Receipt(**proposal_data(request), status=request.status, reason=request.reason,
                   refunded_cents_after=request.refunded_cents_after)


def create_app(*, mode: Literal["guided", "live"] = "guided", session_seconds: float = SESSION_SECONDS,
               extra_origins: tuple[str, ...] = (), report_path: Path = REPORT_PATH,
               frontend_path: Path = FRONTEND_PATH, published_authority: str | None = None,
               published_tls: bool = False, public_live: PublicLive | None = None) -> FastAPI:
    if public_live and (not published_authority or not published_tls or mode != "guided"):
        raise ValueError("Public live inference requires the synthetic HTTPS entry point.")
    public_context = ContextLimits.for_public(public_live.usage.limits.input_bytes) if public_live else None
    authorities = {f"{host}:{PORT}" for host in HOSTS}
    origins = tuple(f"http://{host}" for host in sorted(authorities)) + tuple(map(session_origin, extra_origins))
    if published_authority:
        if mode != "guided" or extra_origins:
            raise ValueError("The public entry point supports guided mode and same-origin requests only.")
        address = urlsplit(f"//{published_authority}")
        port = address.port
        canonical = address.hostname and (address.hostname + (f":{port}" if port else ""))
        if canonical != published_authority or (not published_tls and not port):
            raise ValueError("Set a valid public hostname or IP and the published port.")
        authorities = {published_authority} if published_tls else {
            published_authority, *(f"{loopback}:{port}" for loopback in HOSTS), "127.0.0.1:8501",
        }
        scheme = "https" if published_tls else "http"
        origins = tuple(f"{scheme}://{authority}" for authority in sorted(authorities))
    sessions: dict[str, BrowserSession] = {}
    active_actions = 0

    def expire() -> None:
        now = monotonic()
        for key, item in list(sessions.items()):
            if item.expires_at <= now and not item.lock.locked():
                sessions.pop(key).workspace.close()

    @asynccontextmanager
    async def lifespan(_app):
        async def clean():
            while True:
                await asyncio.sleep(min(30, session_seconds))
                expire()

        cleanup = asyncio.create_task(clean())
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            for item in sessions.values():
                item.workspace.close()
            sessions.clear()

    app = FastAPI(title="AgentTrust API", version="1", lifespan=lifespan, responses={
        status: {"model": ErrorResponse} for status in (403, 404, 409, 422, 429, 503)
    })
    app.add_middleware(RequestGuard, origins=origins, hosts=frozenset(authorities), mode=mode,
                       same_origin=bool(published_authority), require_tls=published_tls)
    if not published_authority:
        app.add_middleware(CORSMiddleware, allow_origins=list(origins), allow_credentials=True,
                           allow_methods=["GET", "POST"], allow_headers=[ACTION_HEADER, "Content-Type"])

    assets = frontend_path / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="dashboard_assets")

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        page = frontend_path / "index.html"
        if not page.is_file():
            raise error(404, "dashboard_not_built", "Build the dashboard in the frontend directory first.")
        return FileResponse(page)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request, exception):
        detail = exception.detail if isinstance(exception.detail, dict) else error_data("http_error", str(exception.detail))
        return JSONResponse(detail, status_code=exception.status_code, headers=exception.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exception):
        return JSONResponse(error_data("invalid_request", "Request failed schema validation."), status_code=422)

    @app.exception_handler(Exception)
    async def internal_error(_request, _exception):
        return JSONResponse(error_data("internal_error", "The API could not complete the request."),
                            status_code=500, headers={"Cache-Control": "no-store"})

    def current(request: Request) -> BrowserSession | None:
        expire()
        item = sessions.get(request.cookies.get(COOKIE, ""))
        return item if item and item.expires_at > monotonic() and item.peer == peer_key(request) else None

    def peer_key(request: Request) -> str:
        if not public_live:
            return ""
        try:
            return public_live.usage.peer_key(request.client.host if request.client else "")
        except ValueError:
            raise error(403, "peer_required", "The public workspace requires a direct connection.") from None

    async def session(request: Request):
        item = current(request)
        if item is None:
            raise error(404, "session_not_found", "Create a session before using the workspace.")
        if item.lock.locked():
            raise error(409, "session_busy", "Wait for the current action to finish.")
        async with item.lock:
            yield item

    def new_session(peer: str) -> tuple[str, BrowserSession]:
        if len(sessions) >= MAX_SESSIONS:
            raise error(429, "session_capacity", "The demo is at session capacity.")
        key = token_urlsafe(32)
        item = BrowserSession(WebSession(sandbox_reads=False), monotonic() + session_seconds, peer=peer)
        sessions[key] = item
        return key, item

    def live_for(item: BrowserSession) -> bool:
        return bool(public_live and public_live.enabled() and not item.guided)

    def session_info(item: BrowserSession) -> SessionInfo:
        seconds = max(1, int(item.expires_at - monotonic()))
        try:
            remaining = public_live.usage.remaining(item.workspace.thread_id, item.peer) if public_live else None
        except sqlite3.Error:
            remaining = None
        return SessionInfo(mode="public_live" if live_for(item) else mode, merchant=DEMO_MERCHANT,
                           expires_in_seconds=seconds, examples=list(EXAMPLES), remaining_live_requests=remaining,
                           guided_fallback_available=bool(public_live), live_paused=bool(public_live and not public_live.enabled()))

    def with_cookie(key: str, item: BrowserSession, response: Response) -> SessionInfo:
        info = session_info(item)
        response.set_cookie(COOKIE, key, max_age=info.expires_in_seconds, httponly=True, samesite="strict",
                            path="/api", secure=published_tls)
        return info

    async def act(item: BrowserSession, *, public_prompt: bool = False, **action) -> None:
        nonlocal active_actions
        if active_actions >= MAX_ACTIVE_ACTIONS:
            raise error(429, "action_capacity", "The demo is at its concurrent action limit.")
        active_actions += 1
        try:
            if public_live and public_prompt:
                transport = MeteredTransport(httpx.AsyncHTTPTransport(trust_env=False, retries=0), public_live.usage,
                                             item.workspace.thread_id, item.peer, public_live.enabled)
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    model = create_groq_model(public_live.api_key, public_client=client,
                                              output_tokens=public_live.usage.limits.output_tokens)
                    await item.workspace.act(mode, **action, public_model=model, public_key=public_live.api_key,
                                             model_error_message=inference_error, context_limits=public_context,
                                             public_input_room=public_live.usage.available_input_bytes)
            else:
                # Decisions and reconciliation never require a provider call.
                await item.workspace.act(mode, **action)
        except ConversationError:
            raise error(409, "workflow_conflict", "Check the stored proposal or receipt before continuing.") from None
        except Exception:
            raise error(503, "workflow_unavailable", "The workflow is temporarily unavailable.") from None
        finally:
            active_actions -= 1

    def pending(item: BrowserSession) -> RefundRequest | None:
        snapshot = item.workspace.pending()
        return item.workspace.request(snapshot.proposal_id) if snapshot else None

    ActiveSession = Annotated[BrowserSession, Depends(session)]

    @app.get("/api/health")
    async def health() -> Health:
        return Health()

    @app.post("/api/session", status_code=201)
    async def create_session(request: Request, response: Response, _body: EmptyRequest | None = None) -> SessionInfo:
        item = current(request)
        if item:
            response.status_code = 200
            return with_cookie(request.cookies[COOKIE], item, response)
        return with_cookie(*new_session(peer_key(request)), response)

    @app.get("/api/session")
    async def session_status(item: ActiveSession) -> SessionInfo:
        return session_info(item)

    def replace_session(request: Request, response: Response, item: BrowserSession, *, guided: bool) -> SessionInfo:
        old_key = request.cookies[COOKIE]
        del sessions[old_key]
        try:
            replacement = new_session(item.peer)
            replacement[1].guided = guided
        except Exception:
            sessions[old_key] = item
            raise
        item.workspace.close()
        return with_cookie(*replacement, response)

    @app.post("/api/session/guided")
    async def use_guided(request: Request, response: Response, item: ActiveSession,
                         _body: EmptyRequest | None = None) -> SessionInfo:
        if mode != "guided":
            raise error(409, "mode_unavailable", "Mode switching is unavailable in local live mode.")
        if item.guided or not public_live:
            return session_info(item)
        return replace_session(request, response, item, guided=True)

    @app.post("/api/session/mode")
    async def switch_mode(body: SessionModeRequest, request: Request, response: Response,
                          item: ActiveSession) -> SessionInfo:
        if mode != "guided":
            raise error(409, "mode_unavailable", "Mode switching is unavailable in local live mode.")
        if body.mode == "public_live":
            if not public_live:
                raise error(409, "live_unavailable", "Live AI Mode is unavailable on this server.")
            if not public_live.enabled():
                raise error(409, "live_paused", "Live AI Mode is currently paused. Guided Demo Mode remains available.")
        active_mode = "public_live" if live_for(item) else mode
        if body.mode == active_mode:
            return session_info(item)
        return replace_session(request, response, item, guided=(body.mode == "guided"))

    @app.post("/api/session/reset")
    async def reset(request: Request, response: Response, item: ActiveSession,
                    _body: EmptyRequest | None = None) -> SessionInfo:
        return replace_session(request, response, item, guided=item.guided)

    @app.get("/api/transactions")
    async def transactions(item: ActiveSession) -> list[Payment]:
        return [Payment(**asdict(row)) for row in item.workspace.payments()]

    @app.get("/api/transactions/{transaction_id}")
    async def transaction(transaction_id: str, item: ActiveSession) -> Payment:
        row = item.workspace.payment(transaction_id)
        if row is None:
            raise error(404, "transaction_not_found", "Transaction not found.")
        return Payment(**asdict(row))

    @app.get("/api/proposals/pending")
    async def pending_proposal(item: ActiveSession) -> Proposal | None:
        review = pending(item)
        return Proposal(**proposal_data(review)) if review else None

    @app.post("/api/chat")
    async def chat(body: ChatRequest, item: ActiveSession) -> ChatReply:
        if body.message.split()[0].lower() in {"/approve", "/reject"}:
            raise error(422, "review_endpoint_required", "Use the explicit proposal approval or rejection endpoint.")
        if body.request_id in item.chats:
            text, saved = item.chats[body.request_id]
            if saved and text == body.message:
                return saved
            raise error(409, "request_conflict", "This request ID was already used.")
        if pending(item):
            raise error(409, "review_pending", "Resolve the pending proposal before sending a new message.")
        public_prompt = live_for(item)
        if public_live and body.expected_mode != ("public_live" if public_prompt else "guided"):
            raise error(409, "mode_changed", "The demo mode changed. Review the current mode before sending again.")
        if len(item.chats) >= MAX_CHATS:
            raise error(429, "chat_limit", "Reset the session to start a new conversation.")
        item.chats[body.request_id] = (body.message, None)
        if item.workspace.state.get("proposal"):
            # Finish recording a committed receipt in the graph before starting another turn.
            await act(item)
        await act(item, prompt=body.message, public_prompt=public_prompt)
        state = item.workspace.state
        latest = state["messages"][-1]
        review = pending(item)
        reply = ChatReply(message=latest.text if isinstance(latest, AIMessage) else None, run_id=state["run_id"],
                          model_turns=state["model_turns"], tool_calls=state["tool_calls"],
                          pending_proposal=Proposal(**proposal_data(review)) if review else None,
                          mode="public_live" if public_prompt else mode)
        item.chats[body.request_id] = (body.message, reply)
        return reply

    async def decide(item: BrowserSession, proposal_id: UUID4, approved: bool) -> Receipt:
        review = item.workspace.request(str(proposal_id))
        if review is None:
            raise error(404, "proposal_not_found", "Proposal not found.")
        if review.status != "PENDING":
            if approved == (review.status != "REJECTED"):
                return receipt_data(review)
            raise error(409, "decision_conflict", "This proposal already has a different outcome.")
        if review.proposal != item.workspace.pending():
            raise error(409, "review_mismatch", "The proposal does not match the current review.")
        if approved and review.policy and review.policy.decision != STANDARD_REVIEW:
            record(item.workspace.trace, item.workspace.thread_id, item.workspace.state.get("run_id"),
                   "authorization", "blocked", proposal_id=str(proposal_id))
            raise error(409, "policy_hold", "Standard approval cannot release this proposal.")
        await act(item, decision=HumanRefundDecision(review.proposal, approved))
        result = item.workspace.request(str(proposal_id))
        if result is None or result.status == "PENDING":
            raise error(409, "review_unresolved", "The review is still pending.")
        return receipt_data(result)

    @app.post("/api/proposals/{proposal_id}/approve")
    async def approve(proposal_id: UUID4, item: ActiveSession, _body: EmptyRequest | None = None) -> Receipt:
        return await decide(item, proposal_id, True)

    @app.post("/api/proposals/{proposal_id}/reject")
    async def reject(proposal_id: UUID4, item: ActiveSession, _body: EmptyRequest | None = None) -> Receipt:
        return await decide(item, proposal_id, False)

    @app.get("/api/receipts/{proposal_id}")
    async def receipt(proposal_id: UUID4, item: ActiveSession) -> Receipt:
        result = item.workspace.request(str(proposal_id))
        if result is None or result.status == "PENDING":
            raise error(404, "receipt_not_found", "Receipt not found.")
        return receipt_data(result)

    @app.get("/api/trajectory", response_model_exclude_unset=True)
    async def trajectory(item: ActiveSession, limit: int = Query(MAX_EVENTS, ge=1, le=MAX_EVENTS)) -> TrajectoryResponse:
        events = item.workspace.events()
        run_id = item.workspace.state.get("run_id")
        latest = [row for row in events if row["run_id"] == run_id]
        context = next((row for row in reversed(latest) if row["event_type"] == "context"), None)
        return TrajectoryResponse(events=events[-limit:], latest_run=metrics(latest), latest_context=context)

    @app.get("/api/evaluation")
    async def evaluation() -> EvaluationReport:
        try:
            return EvaluationReport.model_validate_json(report_path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            raise error(404, "evaluation_unavailable", "Run the offline evaluator to generate the report.") from None

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the single-worker AgentTrust API on loopback.")
    parser.add_argument("--live", action="store_true", help="Use local Groq for synthetic payment workflows.")
    args = parser.parse_args()
    extra = tuple(origin.strip() for origin in os.getenv("AGENTTRUST_API_ORIGINS", "").split(",") if origin.strip())
    uvicorn.run(create_app(mode="live" if args.live else "guided", extra_origins=extra),
                host="127.0.0.1", port=PORT, workers=1, proxy_headers=False, limit_concurrency=64, timeout_keep_alive=5)
