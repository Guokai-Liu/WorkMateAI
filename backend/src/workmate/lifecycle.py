"""Document-wide withdrawal. Only the reviewed set of revisions is ever enqueued."""

from fastapi import FastAPI, Request
from sqlalchemy import Connection, Engine
from starlette.concurrency import run_in_threadpool

from .api import DOCUMENTS, token
from .db import transaction, visible_read
from .document_store import Access
from .index_state import utc_now
from .indexing import checksum
from .publication import Hash, Reindex, command
from .store import Problem, record, replay, row, sql

PATH = DOCUMENTS + "/{did}"


class Withdrawal(Reindex):
    review_sha256: Hash
    confirm: bool


class Retry(Reindex):
    confirm: bool


def impact(db: Connection, did: str, owner: str) -> dict:
    doc = dict(row(db, "SELECT * FROM document WHERE id=?", did))
    versions = [
        tuple(r)
        for r in sql(
            db,
            """SELECT id,revision,raw_sha256,chunk_count FROM document_version v
        WHERE document_id=? AND NOT EXISTS(SELECT 1 FROM withdrawn_version w WHERE w.version_id=v.id)
        ORDER BY revision""",
            did,
        )
    ]
    generations = [
        tuple(r)
        for r in sql(
            db,
            """SELECT version_id,generation,status,manifest FROM index_generation g
        WHERE document_id=? AND NOT EXISTS(SELECT 1 FROM withdrawn_version w WHERE w.version_id=g.version_id)
        ORDER BY version_id,generation""",
            did,
        )
    ]
    answers = sql(
        db,
        """SELECT count(*) FROM answer_origin a JOIN document_version v ON v.id=a.version_id
        WHERE v.document_id=? AND NOT EXISTS(SELECT 1 FROM withdrawn_version w WHERE w.version_id=v.id)""",
        did,
    ).scalar()
    return {
        "expected_version": doc["version"],
        "active_version_id": doc["active_version_id"],
        "revisions": [v[1] for v in versions],
        "chunks": sum(v[3] for v in versions),
        "generations": len(generations),
        "answers": answers,
        "review_sha256": checksum([owner, doc, versions, generations, answers]),
    }


def status(engine: Engine, access: Access, did: str) -> dict:
    with visible_read(engine) as db:
        owner = access.check(db)
        batches = [
            dict(r)
            for r in sql(
                db,
                """SELECT batch,count(*) AS total,sum(state='done') AS done,
            sum(state='failed') AS failed,max(attempts) AS attempts,max(error) AS error
            FROM cleanup_job WHERE document_id=? GROUP BY batch ORDER BY batch DESC""",
                did,
            ).mappings()
        ]
        return {"impact": impact(db, did, owner), "batches": batches}


def receipt(did: str, batch: int) -> dict:
    return {
        "document_id": did,
        "version": batch,
        "status": "withdrawn",
        "cleanup_status": "pending",
    }


def withdraw(engine: Engine, access: Access, did: str, key: str, body: Withdrawal) -> dict:
    with transaction(engine, True) as db:
        owner = access.check(db)
        fingerprint = checksum(body.model_dump())
        prior = row(
            db,
            "SELECT * FROM withdrawal WHERE document_id=? AND actor=? AND request_key=?",
            did,
            owner,
            key,
        )
        if prior:
            if prior["digest"] != fingerprint:
                raise Problem(409, "KEY_CONFLICT")
            return receipt(did, prior["version"])
        review = impact(db, did, owner)
        if not body.confirm:
            raise Problem(422, "CONFIRM_REQUIRED")
        if review["expected_version"] != body.expected_version:
            raise Problem(412, "VERSION_CONFLICT")
        if not review["revisions"] or review["review_sha256"] != body.review_sha256:
            raise Problem(409, "STALE_REVIEW")
        batch = body.expected_version + 1

        def require(count: int, statement: str, *params: object) -> None:
            if sql(db, statement, *params).rowcount != count:
                raise Problem(503, "STORAGE")

        require(
            1,
            "INSERT INTO withdrawal VALUES(?,?,?,?,?,?)",
            did,
            batch,
            owner,
            key,
            fingerprint,
            utc_now(),
        )
        n = len(review["revisions"])
        require(
            n,
            """INSERT INTO withdrawn_version SELECT id FROM document_version v WHERE document_id=?
            AND NOT EXISTS(SELECT 1 FROM withdrawn_version w WHERE w.version_id=v.id)""",
            did,
        )
        require(
            n,
            """INSERT INTO cleanup_job(document_id,batch,version_id,generation,target)
            SELECT document_id,?,id,0,'content' FROM document_version v WHERE document_id=?
            AND NOT EXISTS(SELECT 1 FROM cleanup_job j WHERE j.version_id=v.id)""",
            batch,
            did,
        )
        require(
            review["generations"],
            """INSERT INTO cleanup_job(document_id,batch,version_id,generation,target)
            SELECT j.document_id,j.batch,j.version_id,g.generation,'vector'
            FROM cleanup_job j JOIN index_generation g USING(version_id,document_id)
            WHERE j.document_id=? AND j.batch=? AND j.generation=0""",
            did,
            batch,
        )
        sql(
            db,
            """UPDATE index_generation SET status='failed',error='INTERRUPTED',http_status=409
            WHERE document_id=? AND status='indexing'""",
            did,
        )
        if row(db, "SELECT 1 FROM index_generation WHERE document_id=? AND status='indexing'", did):
            raise Problem(503, "STORAGE")
        if review["active_version_id"] is None:
            require(
                1,
                "UPDATE document SET version=? WHERE id=? AND version=? AND active_version_id IS NULL",
                batch,
                did,
                body.expected_version,
            )
        else:
            require(
                1,
                "UPDATE document SET version=?,active_version_id=NULL WHERE id=? AND version=? AND active_version_id=?",
                batch,
                did,
                body.expected_version,
                review["active_version_id"],
            )
        return receipt(did, batch)


def retry(engine: Engine, access: Access, did: str, batch: int, key: str, body: Retry) -> dict:
    with transaction(engine, True) as db:
        owner = access.check(db)
        scope = (owner, "cleanup", did, key)
        fp, hit = replay(db, scope, dict(body.model_dump(), batch=batch))
        if not hit:
            if not body.confirm:
                raise Problem(422, "CONFIRM_REQUIRED")
            if not row(
                db, "SELECT 1 FROM document WHERE id=? AND version=?", did, body.expected_version
            ):
                raise Problem(412, "VERSION_CONFLICT")
            if not sql(
                db,
                """UPDATE cleanup_job SET state='pending', error=NULL
                WHERE document_id=? AND batch=? AND state='failed'""",
                did,
                batch,
            ).rowcount:
                raise Problem(409, "NOT_FAILED")
            record(db, scope, fp, str(batch))
        return {"batch": batch, "result": "retry_recorded"}


def install_lifecycle(app: FastAPI) -> None:
    engine = app.state.engine

    @app.get(PATH + "/lifecycle")
    def progress(req: Request, did: str) -> dict:
        return status(engine, Access(token(req), did=did), did)

    @app.delete(PATH, status_code=202)
    async def remove(req: Request, did: str) -> dict:
        access, key, body = await command(req, None, Withdrawal, did=did)
        if req.headers.getlist("if-match") != [f'"{body.expected_version}"']:
            raise Problem(412, "VERSION_CONFLICT")
        return await run_in_threadpool(withdraw, engine, access, did, key, body)

    @app.post(PATH + "/cleanup/{batch}/retry", status_code=202)
    async def requeue(req: Request, did: str, batch: int) -> dict:
        access, key, body = await command(req, None, Retry, did=did)
        if not 1 <= batch < 2**62:
            raise Problem(422, "INVALID_INPUT")
        return await run_in_threadpool(retry, engine, access, did, batch, key, body)
