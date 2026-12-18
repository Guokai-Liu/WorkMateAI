import logging
import re
import secrets
import time
from typing import Annotated, Literal

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from . import business, confirmations, engineering, hybrid_contract, onboarding, telemetry, tickets
from .db import transaction, visible_read
from .store import (
    Problem,
    actor,
    conversations,
    digest,
    enqueue,
    history,
    owned,
    record,
    replay,
    row,
    sql,
    stamp,
    uid,
)

COOKIE = "wm_session"
BASE = "/api/v1"
DOCUMENTS = BASE + "/documents"
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Limit = Annotated[int, Query(ge=1, le=100)]
ORIGINS = {"http://127.0.0.1:5173", "http://127.0.0.1:5174", "http://127.0.0.1:8000"}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class NodeReview(Body):
    version: int = Field(ge=1, le=2**31)


class NodeDecision(Body):
    review_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: bool


class Transition(Body):
    to: tickets.Status
    version: int = Field(ge=1, le=2**62)
    note: str = Field(default="", max_length=500)

    @field_validator("note", mode="before")
    @classmethod
    def valid_note(cls, v):
        import unicodedata

        if not isinstance(v, str) or len(v) > 500:
            raise Problem(422, "INVALID_INPUT")
        v = v.replace("\r\n", "\n")
        # Reject controls before stripping. A note needs visible base characters.
        if any(
            (unicodedata.category(c).startswith("C") and c not in "\n\t")
            or c in "\u115f\u1160\u2800\u3164\uffa0"
            for c in v
        ):
            raise Problem(422, "INVALID_INPUT")
        if v and not any(unicodedata.category(c)[0] in "LNPS" for c in v):
            raise Problem(422, "NOTE_REQUIRED")
        return v


class Proposal(Body):
    action: Literal["create_ticket", "create_application"]
    reason: str = Field(default="", max_length=500)
    _validate = field_validator("reason", mode="before")(Transition.valid_note)


class Decision(Body):
    decision: Literal["confirm", "cancel"]
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Approval(Body):
    decision: Literal["approve", "reject"]
    reason: str = Field(default="", max_length=500)
    version: int = Field(ge=1, le=2**62)
    _validate = field_validator("reason", mode="before")(Transition.valid_note)


class Login(Body):
    fixture_alias: Literal["lin", "chen", "zhou", "it_north", "it_south", "engineer"]


class Conversation(Body):
    title: str = Field(default="新对话", min_length=1, max_length=80)


class Message(Body):
    text: str = Field(min_length=1)
    client_message_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")
    mode: Literal["chat", "knowledge", "bailian", "agent", "hybrid"] = "chat"
    reply_to_run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    rag_scope: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")

    @field_validator("text")
    @classmethod
    def check_size(cls, v: str) -> str:
        if len(v) > 4000:
            raise Problem(413, "TOO_LONG")
        return v


def token(req: Request) -> str:
    return req.cookies.get(COOKIE, "")


def auth(db, req: Request) -> str:
    csrf = None if req.method == "GET" else req.headers.get("x-csrf-token", "")
    return actor(db, token(req), csrf)["user_ref"]


def is_upload(req: Request) -> bool:
    return req.method == "POST" and bool(
        re.fullmatch(DOCUMENTS + r"(?:/[0-9a-f]{32}/versions)?", req.scope["path"])
    )


def install(app: FastAPI) -> None:
    engine = app.state.engine
    mode, _, _, config = app.state.identity
    scope_id = f"{mode}:{config}"
    # Return only a fixed display identity with the matching session scope.
    label = getattr(app.state.runner.provider, "model_label", None)

    rag = app.state.runner.rag

    engineering.install(app)

    def session_info(employee: dict) -> dict:
        result = dict(employee, provider_scope=scope_id, model_label=label)
        if employee["role"] == "employee" and hasattr(app.state, "policy_jobs"):
            result["policy_extraction"] = True
        if employee["role"] == "employee" and hasattr(app.state, "hybrid_index"):
            result["hybrid_search"] = {
                "label": hybrid_contract.LABEL,
                "strategy": hybrid_contract.STRATEGY,
            }
        if employee["role"] == "employee" and hasattr(app.state, "intern_jobs"):
            result["policy_agent"] = {
                "label": "制度分析助手（离线模拟）",
                "strategy": "question-vector+bm25+rrf+top5-rerank",
            }
        if (
            rag
            and employee["role"] == "employee"
            and (rag.mode == "simulation" or employee["user_ref"] == rag.employee)
        ):
            result["rag"] = {"mode": rag.mode, "scope": rag.scope}
        return result

    def error(req: Request, status: int, code: str):
        return JSONResponse(
            {
                "error": {"code": code, "retryable": status in (429, 503)},
                "request_id": req.state.ref,
            },
            status_code=status,
            headers={
                "X-Request-ID": req.state.ref,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                **({"Retry-After": "60"} if status == 429 else {}),
            },
        )

    @app.exception_handler(Problem)
    async def failure(req, exc):
        return error(req, exc.status, exc.code)

    @app.exception_handler(RequestValidationError)
    async def invalid(req, exc):
        return error(req, 422, "INVALID_INPUT")

    @app.exception_handler(SQLAlchemyError)
    async def database(req, exc):
        return error(req, 503, "STORAGE")

    @app.middleware("http")
    async def local(req: Request, call_next):
        req.state.ref = uid()
        origin = req.headers.get("origin")
        host = req.headers.get("host", "")
        if (
            len(req.headers.getlist("host")) != 1
            or len(req.headers.getlist("origin")) > 1
            or "http://" + host not in ORIGINS
        ) or ((origin or req.method != "GET") and origin != "http://" + host):
            return error(req, 403, "ORIGIN")
        if req.headers.get("sec-fetch-site") == "cross-site":
            return error(req, 403, "ORIGIN")
        length = req.headers.get("content-length", "0")
        if not is_upload(req) and (
            not length.isdecimal() or len(length) > 10 or int(length) > 65536
        ):
            return error(req, 413, "TOO_LONG")
        if app.state.conflict and req.url.path != BASE + "/health":
            return error(req, 409, "MODE_CONFLICT")
        res = await call_next(req)
        res.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Request-ID": req.state.ref,
                "X-Content-Type-Options": "nosniff",
            }
        )
        logging.getLogger("workmate").info("request=%s status=%s", req.state.ref, res.status_code)
        return res

    @app.post(BASE + "/demo/sessions", status_code=201)
    def login(req: Request, res: Response, body: Login):
        with transaction(engine, True) as db:
            if row(
                db,
                "SELECT 1 FROM session WHERE token_hash=? AND expires>?",
                digest(token(req)),
                time.time(),
            ):
                auth(db, req)
            sql(
                db,
                "DELETE FROM session WHERE token_hash=? OR expires<=?",
                digest(token(req)),
                time.time(),
            )
            if telemetry.installed(db):
                engineering.principal(db, token(req), req.headers.get("x-csrf-token", ""))
                sql(
                    db,
                    "DELETE FROM engineering_session WHERE token_hash=? OR expires<=?",
                    digest(token(req)),
                    time.time(),
                )
            if body.fixture_alias == "engineer":
                engineering.require(
                    mode == "mock"
                    and (not rag or rag.mode == "simulation")
                    and telemetry.installed(db)
                    and row(db, "SELECT 1 FROM engineering_grant WHERE principal='engineer'")
                )
                new = secrets.token_urlsafe(32)
                sql(
                    db,
                    "INSERT INTO engineering_session VALUES(?,'engineer',?)",
                    digest(new),
                    time.time() + 28800,
                )
                res.set_cookie(
                    COOKIE, new, httponly=True, samesite="strict", max_age=28800, path=BASE
                )
                return session_info(engineering.principal(db, new))
            if body.fixture_alias == "zhou":
                if mode == "real":
                    raise Problem(403, "DEVICE_ACCESS")
                # Provision the empty demo identity on demand. Upgrading never changes old identities.
                sql(
                    db,
                    "INSERT INTO employee(id,name) VALUES('zhou','周遥') ON CONFLICT(id) DO NOTHING",
                )
            new = secrets.token_urlsafe(32)
            sql(
                db,
                "INSERT INTO session VALUES(?,?,?)",
                digest(new),
                body.fixture_alias,
                time.time() + 28800,
            )
            res.set_cookie(COOKIE, new, httponly=True, samesite="strict", max_age=28800, path=BASE)
            return session_info(actor(db, new))

    @app.get(BASE + "/me")
    def me(req: Request):
        with transaction(engine) as db:
            return session_info(engineering.principal(db, token(req)) or actor(db, token(req)))

    def still_signed_in(req: Request, owner: str) -> None:
        # A switch can delete this session while a WAL reader still sees it.
        with transaction(engine) as fresh:
            if auth(fresh, req) != owner:
                raise Problem(401, "SESSION_EXPIRED")

    def business_user(db, req: Request) -> dict:
        if mode not in ("mock", "disabled") or (rag and rag.mode != "simulation"):
            raise Problem(403, "OFFLINE_ONLY")
        return actor(
            db, token(req), req.headers.get("x-csrf-token", None if req.method == "GET" else "")
        )

    def business_read(req, reader, accepted=()):
        if (
            len(req.headers.getlist("x-csrf-token")) > 1
            or any(
                k not in accepted or len(req.query_params.getlist(k)) != 1 for k in req.query_params
            )
            or req.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in req.headers
        ):
            raise Problem(422, "INVALID_INPUT")
        with visible_read(engine) as db:
            user = business_user(db, req)
            result = reader(db, user)
        with transaction(engine) as db:
            if business_user(db, req) != user:
                raise Problem(403, "ACCESS_CHANGED")
        return result

    @app.get(BASE + "/me/profile")
    def profile(req: Request):
        return business_read(req, business.profile)

    @app.get(BASE + "/devices")
    def devices_page(
        req: Request,
        status: business.DeviceState | None = None,
        cursor: str | None = None,
        limit: Limit = 20,
    ):
        return business_read(
            req,
            lambda db, u: business.devices(db, u, status, cursor, limit),
            ("status", "cursor", "limit"),
        )

    @app.get(BASE + "/devices/{asset_no}")
    def device_history(req: Request, asset_no: str):
        return business_read(req, lambda db, u: business.device(db, u, asset_no))

    @app.get(BASE + "/inventory")
    def inventory(
        req: Request,
        sku: Annotated[
            str | None, Query(pattern=r"^[A-Z0-9]+(-[A-Z0-9]+)*$", max_length=40)
        ] = None,
        cursor: str | None = None,
        limit: Limit = 20,
    ):
        return business_read(
            req,
            lambda db, u: business.inventory(db, u, sku, cursor, limit),
            ("sku", "cursor", "limit"),
        )

    @app.get(BASE + "/applications")
    def applications(
        req: Request,
        status: business.RequestState | None = None,
        cursor: str | None = None,
        limit: Limit = 20,
    ):
        return business_read(
            req,
            lambda db, u: business.applications(db, u, status, cursor, limit),
            ("status", "cursor", "limit"),
        )

    @app.get(BASE + "/applications/{number}")
    def application(req: Request, number: str):
        return business_read(req, lambda db, u: business.application(db, u, number))

    @app.get(BASE + "/services/{service}")
    def service_status(req: Request, service: business.Service):
        snapshot = business_read(
            req, lambda db, _: row(db, "SELECT * FROM service_snapshot WHERE service=?", service)
        )
        return business.service(dict(snapshot) if snapshot else None, service)

    def human(req: Request, operation, *, proposal=False):
        if (
            req.query_params
            or len(req.headers.getlist("x-csrf-token")) > 1
            or (req.method == "POST" and len(req.headers.getlist("idempotency-key")) != 1)
        ):
            raise Problem(422, "INVALID_INPUT")
        with transaction(engine, True) as db:
            user = business_user(db, req)
            result = operation(db, user)
            if req.method == "POST" and not isinstance(result, Problem):
                if "run_id" in result and not proposal:
                    telemetry.bind(db, req.state.ref, result["run_id"], "confirmation")
                elif "approval_id" in result:
                    rid = sql(
                        db, "SELECT run_id FROM confirmation WHERE result_ref=?", result["number"]
                    ).scalar_one()
                    telemetry.bind(db, req.state.ref, rid, "approval")
            if business_user(db, req) != user:
                raise Problem(403, "ACCESS_CHANGED")
        # Stale and expired decisions persist their terminal state before returning the conflict.
        if isinstance(result, Problem):
            raise result
        return result

    @app.get(BASE + "/onboarding")
    def onboarding_board(req: Request):
        return business_read(req, onboarding.board)

    @app.post(BASE + "/onboarding/{node}/review")
    def node_review(req: Request, node: str, body: NodeReview, key: Key):
        return human(req, lambda db, u: onboarding.review(db, u, node, body.version, key))

    @app.post(BASE + "/onboarding/{node}/confirm")
    def node_confirm(req: Request, node: str, body: NodeDecision, key: Key):
        return human(req, lambda db, u: onboarding.decide(db, u, node, body.model_dump(), key))

    @app.post(BASE + "/runs/{rid}/proposals", status_code=201)
    def proposal(req: Request, rid: str, body: Proposal, key: Key):
        return human(
            req,
            lambda db, u: confirmations.propose(
                db,
                u["user_ref"],
                rid,
                body.model_dump(),
                key,
                digest(token(req)),
                trace_ref=req.state.ref,
            ),
            proposal=True,
        )

    @app.get(BASE + "/confirmations/{card_id}")
    def confirmation(req: Request, card_id: str):
        return human(
            req, lambda db, u: confirmations.view(db, confirmations.get(db, u["user_ref"], card_id))
        )

    @app.post(BASE + "/confirmations/{card_id}/decision")
    def decision(req: Request, card_id: str, body: Decision, key: Key):
        return human(
            req,
            lambda db, u: confirmations.decide(db, u["user_ref"], card_id, body.model_dump(), key),
        )

    @app.post(BASE + "/applications/{number}/approval")
    def approval(req: Request, number: str, body: dict, key: Key):
        from pydantic import ValidationError

        def apply(db, u):
            confirmations.review_target(db, u, number)
            try:
                data = Approval.model_validate(body)
            except ValidationError:
                raise Problem(422, "INVALID_INPUT") from None
            return confirmations.approve(db, u, number, data.model_dump(), key)

        return human(req, apply)

    @app.get(BASE + "/tickets")
    def my_tickets(
        req: Request,
        status: tickets.Status | None = None,
        cursor: str | None = None,
        limit: Limit = 50,
    ):
        return business_read(
            req,
            lambda db, u: tickets.listing(db, u, status, cursor, limit),
            ("status", "cursor", "limit"),
        )

    @app.get(BASE + "/tickets/{number}")
    def ticket(req: Request, number: str):
        return business_read(req, lambda db, u: tickets.detail(db, u, number))

    @app.post(BASE + "/tickets/{number}/transitions")
    def move(req: Request, number: str, body: Transition, key: Key):
        if (
            req.query_params
            or len(req.headers.getlist("idempotency-key")) != 1
            or len(req.headers.getlist("x-csrf-token")) > 1
        ):
            raise Problem(422, "INVALID_INPUT")
        with transaction(engine, True) as db:
            user = business_user(db, req)
            receipt = tickets.transition(db, user, number, body.model_dump(), key)
            if business_user(db, req) != user:
                raise Problem(403, "ACCESS_CHANGED")
            return receipt

    @app.get(BASE + "/me/devices")
    def my_devices(req: Request):
        from .devices import list_my_devices

        if (
            req.query_params
            or req.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in req.headers
        ):
            raise Problem(422, "INVALID_INPUT")
        with visible_read(engine) as db:
            owner = actor(db, token(req), req.headers.get("x-csrf-token"))["user_ref"]
            items = list_my_devices(db, owner)
        still_signed_in(req, owner)
        return {"items": items}

    @app.delete(BASE + "/demo/sessions/current", status_code=204)
    def logout(req: Request, res: Response):
        with transaction(engine, True) as db:
            if engineering.principal(db, token(req), req.headers.get("x-csrf-token", "")):
                sql(db, "DELETE FROM engineering_session WHERE token_hash=?", digest(token(req)))
            else:
                auth(db, req)
                sql(db, "DELETE FROM session WHERE token_hash=?", digest(token(req)))
            res.delete_cookie(COOKIE, path=BASE)

    @app.post(BASE + "/conversations", status_code=201)
    def create(req: Request, body: Conversation, key: Key):
        with transaction(engine, True) as db:
            owner = auth(db, req)
            scope = (owner, "create", "collection", key)
            fp, cid = replay(db, scope, body.model_dump())
            if not cid:
                cid = uid()
                sql(db, "INSERT INTO conversation VALUES(?,?,?,?)", cid, owner, body.title, stamp())
                record(db, scope, fp, cid)
            return dict(owned(db, cid, owner))

    @app.get(BASE + "/citations/{ref}")
    def citation(req: Request, ref: str):
        from .knowledge import source

        with visible_read(engine) as db:
            return source(db, auth(db, req), ref)

    @app.get(BASE + "/conversations")
    def listing(req: Request, cursor: str | None = None, limit: Limit = 30):
        with transaction(engine) as db:
            return conversations(db, auth(db, req), cursor, limit)

    @app.get(BASE + "/conversations/{cid}/messages")
    def messages(
        req: Request,
        cid: str,
        cursor: Annotated[int, Query(gt=0, le=2**62)] = 2**62,
        limit: Limit = 40,
        client_message_id: str | None = None,
    ):
        with visible_read(engine) as db:
            from .knowledge import project

            owner = auth(db, req)
            owned(db, cid, owner)
            page = history(db, cid, cursor, limit, client_message_id)
            traced = mode == "mock" and telemetry.installed(db)
            for item in page["items"]:
                if traced and item["status"] in ("failed", "interrupted"):
                    original = row(
                        db,
                        "SELECT request_id FROM trace_request WHERE run_id=? AND owner_id=? ORDER BY rowid LIMIT 1",
                        item["run_id"],
                        owner,
                    )
                    if original:
                        item["request_id"] = engineering.identifier(original["request_id"])
                if item["channel"] == "agent":
                    from . import devices, ticket_tools

                    if item.pop("_confirmation", False):
                        confirmations.project(db, owner, item)
                        continue
                    if item.pop("_assist", False):
                        from . import agent_loop

                        agent_loop.project(db, owner, item, digest(token(req)))
                        continue
                    tools = ticket_tools if item.pop("_ticket", False) else devices
                    tools.project(db, owner, item)
                else:
                    project(db, owner, item)
        if any(item["channel"] == "agent" for item in page["items"]):
            still_signed_in(req, owner)
        return page

    @app.post(BASE + "/conversations/{cid}/messages", status_code=202)
    def send(req: Request, cid: str, body: Message, key: Key):
        scope = req.headers.get("x-provider-scope")
        if (scope is not None or mode == "real") and scope != scope_id:
            raise Problem(409, "MODE_CHANGED")
        if app.state.worker is not None and app.state.worker.done():
            raise Problem(503, "WORKER_STOPPED")
        if body.mode == "hybrid" and not hasattr(app.state, "hybrid_index"):
            raise Problem(404, "NOT_FOUND")
        with transaction(engine, True) as db:
            owner = auth(db, req)
            if (body.mode == "bailian") != (body.rag_scope is not None):
                raise Problem(422, "INVALID_INPUT")
            result = enqueue(
                db,
                owner,
                cid,
                key,
                body.model_dump(exclude_none=True),
                app.state.identity,
                rag=rag,
                session_hash=digest(token(req)),
                trace_ref=req.state.ref
                if mode == "mock" and (not rag or rag.mode == "simulation")
                else None,
            )
            return result
