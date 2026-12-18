"""Document permissions, key replay and short SQLite units of work."""

import json
from dataclasses import dataclass, field

from sqlalchemy import Connection, Engine

from . import index_state as state
from .db import transaction, visible_read
from .store import Problem, actor, digest, row, sql, stamp, uid


@dataclass(frozen=True)
class Access:
    cookie: str = field(repr=False)
    csrf: str | None = field(default=None, repr=False)
    did: str | None = None

    def check(self, db: Connection, scope: str | None = None) -> str:
        current = actor(db, self.cookie, self.csrf)
        if current["role"] != "it":
            raise Problem(403, "IT_REQUIRED")
        owner = current["user_ref"]
        if self.did is not None:
            if not row(
                db,
                """SELECT 1 FROM document d JOIN document_grant g ON g.scope=d.scope
                   WHERE d.id=? AND g.employee_id=?""",
                self.did,
                owner,
            ):
                raise Problem(404, "NOT_FOUND")
        elif scope is not None and not row(
            db, "SELECT 1 FROM document_grant WHERE employee_id=? AND scope=?", owner, scope
        ):
            raise Problem(404, "NOT_FOUND")
        return owner


def listing(engine: Engine, access: Access, cursor: str | None, limit: int) -> dict:
    with visible_read(engine) as db:
        owner = access.check(db)
        if access.did is None:
            selector = """ FROM document d JOIN document_grant g ON d.scope=g.scope
                WHERE g.employee_id=?"""
            args = [owner]
            if cursor is not None:
                previous = row(db, "SELECT d.created_at" + selector + " AND d.id=?", owner, cursor)
                if not previous:
                    raise Problem(404, "NOT_FOUND")
                selector += " AND (d.created_at,d.id)<(?,?)"
                args.extend([previous["created_at"], cursor])
            query = (
                """SELECT d.id,d.title,d.scope,d.category,d.version,d.active_version_id,d.created_at"""
                + selector
                + " ORDER BY d.created_at DESC,d.id DESC LIMIT ?"
            )
        else:
            args = [access.did]
            query = """SELECT id,revision,document_version,status,filename,format,byte_count,
                raw_sha256,rule,chunk_count,effective_from,effective_to,created_at
                FROM document_version WHERE document_id=?"""
            if cursor is not None:
                previous = row(
                    db,
                    "SELECT revision FROM document_version WHERE document_id=? AND id=?",
                    access.did,
                    cursor,
                )
                if not previous:
                    raise Problem(404, "NOT_FOUND")
                args.append(previous["revision"])
                query += " AND revision<?"
            query += " ORDER BY revision DESC LIMIT ?"
        items = [dict(r) for r in sql(db, query, *args, limit + 1).mappings()]
        now = state.utc_now()
        if access.did is None:
            for item in items[:limit]:
                fact = state.publication(db, item["id"], now)
                item["publication"] = fact
                if not fact or not fact["effective"]:
                    item["active_version_id"] = None
        else:
            fact = state.publication(db, access.did, now)
            for item in items[:limit]:
                if state.withdrawn(db, item["id"]):
                    item.update(status="withdrawn", filename=None, publication=None, index=None)
                    continue
                if fact and fact["version_id"] == item["id"]:
                    item["status"] = "active" if fact["effective"] else "expired"
                elif row(db, "SELECT 1 FROM publication WHERE version_id=?", item["id"]):
                    item["status"] = "retired"
                item["index"] = state.progress(state.latest(db, item["id"]))
                item["publication"] = fact if fact and fact["version_id"] == item["id"] else None
        return {
            "items": items[:limit],
            "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
        }


@dataclass(frozen=True)
class Submission:
    access: Access
    key: str
    meta: dict
    checksum: str

    def identity(self, owner: str) -> tuple[str, ...]:
        did = self.access.did
        return owner, "revise" if did else "create", did or "collection", self.key

    def fingerprint(self) -> str:
        return digest(json.dumps([self.meta, self.checksum], sort_keys=True, separators=(",", ":")))

    def inspect(self, db: Connection) -> tuple[str, dict | None]:
        owner = self.access.check(db, self.meta.get("scope"))
        hit = row(
            db,
            """SELECT r.digest, v.document_id,v.id AS version_id,v.revision,
                     v.document_version AS version,v.status,v.chunk_count,d.scope
                   FROM document_receipt r JOIN document_version v ON v.id=r.version_id
                   JOIN document d ON d.id=v.document_id
                   WHERE r.actor=? AND r.operation=? AND r.target=? AND r.request_key=?""",
            *self.identity(owner),
        )
        if hit:
            # A collection key may refer to a scope the caller has since lost.
            self.access.check(db, hit["scope"])
            if hit["digest"] != self.fingerprint():
                raise Problem(409, "KEY_CONFLICT")
            return owner, {k: v for k, v in hit.items() if k not in ("digest", "scope")}
        if self.access.did and not row(
            db,
            "SELECT 1 FROM document WHERE id=? AND version=?",
            self.access.did,
            self.meta["expected_version"],
        ):
            raise Problem(409, "VERSION_CONFLICT")
        return owner, None


def commit(engine: Engine, request: Submission, raw: bytes, parsed: dict) -> dict:
    meta = request.meta
    did = request.access.did or uid()
    vid = uid()
    chunks = [
        (
            uid(),
            did,
            vid,
            c["ordinal"],
            json.dumps(c["headings"], ensure_ascii=False),
            c["first_paragraph"],
            c["last_paragraph"],
            *(
                c["span"][name]
                for name in ("start", "end", "source_start", "source_end", "byte_start", "byte_end")
            ),
            c["text"],
            c["text_sha256"],
        )
        for c in parsed["chunks"]
    ]
    with transaction(engine, True) as db:
        owner, receipt = request.inspect(db)
        if receipt:
            return receipt
        now = stamp()
        if request.access.did:
            version = meta["expected_version"] + 1
            if (
                sql(
                    db,
                    "UPDATE document SET version=version+1 WHERE id=? AND version=?",
                    did,
                    version - 1,
                ).rowcount
                != 1
            ):
                raise Problem(409, "VERSION_CONFLICT")
            revision = sql(
                db, "SELECT max(revision)+1 FROM document_version WHERE document_id=?", did
            ).scalar_one()
        else:
            version = revision = 1
            sql(
                db,
                """INSERT INTO document(id,title,scope,category,created_by,created_at,version)
                    VALUES(?,?,?,?,?,?,1)""",
                did,
                meta["title"],
                meta["scope"],
                meta["category"],
                owner,
                now,
            )
        sql(
            db,
            """INSERT INTO document_version
               (id,document_id,revision,document_version,created_by,created_at,status,filename,
               format,rule,raw_sha256,byte_count,chunk_count,effective_from,effective_to)
               VALUES(?,?,?,?,?,?,'draft',?,?,?,?,?,?,?,?)""",
            vid,
            did,
            revision,
            version,
            owner,
            now,
            meta["filename"],
            meta["filename"].rsplit(".", 1)[1].lower(),
            parsed["rule"],
            request.checksum,
            len(raw),
            len(chunks),
            meta["effective_from"],
            meta["effective_to"],
        )
        sql(
            db,
            "INSERT INTO document_original(id,document_id,version_id,content) VALUES(?,?,?,?)",
            uid(),
            did,
            vid,
            raw,
        )
        db.exec_driver_sql(
            """INSERT INTO chunk
            (id,document_id,version_id,ordinal,headings,first_paragraph,last_paragraph,
            start,end,source_start,source_end,byte_start,byte_end,text,text_sha256)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            chunks,
        )
        sql(
            db,
            "INSERT INTO document_receipt VALUES(?,?,?,?,?,?,?)",
            *request.identity(owner),
            request.fingerprint(),
            did,
            vid,
        )
        return {
            "document_id": did,
            "version_id": vid,
            "version": version,
            "revision": revision,
            "status": "draft",
            "chunk_count": len(chunks),
        }
