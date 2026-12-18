"""One withdrawn revision per transaction. A process crash leaves the job pending."""

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .db import transaction
from .indexing import checksum
from .store import row, sql


class Incomplete(Exception):
    pass


def require(condition: bool) -> None:
    if not condition:
        raise Incomplete


def check_outputs(db: Connection, vid: str) -> int:
    # An untraceable completed answer from a legacy import could belong to
    # any published revision. Never certify its cleanup by counting zero rows.
    expected = sql(db, "SELECT count(*) FROM answer_origin WHERE version_id=?", vid).scalar_one()
    if not row(db, "SELECT 1 FROM publication WHERE version_id=?", vid):
        require(expected == 0)
        return 0
    require(
        not row(
            db,
            """SELECT 1 FROM agent_run r
            LEFT JOIN knowledge_result k ON k.run_id=r.id
            LEFT JOIN answer_origin a ON a.message_id=k.message_id
            WHERE r.channel='knowledge' AND r.status='completed'
            AND (k.run_id IS NULL OR (k.reason='ok' AND a.message_id IS NULL)) LIMIT 1""",
        )
    )
    # A pre-fix origin may point *away* from this publication. Check all
    # bindings under the write lock, even when this target has zero origins.
    total = sql(db, "SELECT count(*) FROM answer_origin").scalar_one()
    verified = 0
    for mid, rid, text, count, seal, origin, generation, state in sql(
        db,
        """SELECT a.message_id,r.id,m.text,k.claim_count,k.seal,a.version_id,p.generation,j.state
         FROM answer_origin a JOIN publication p ON p.version_id=a.version_id
         LEFT JOIN cleanup_job j ON j.version_id=a.version_id AND j.generation=0
         JOIN knowledge_result k ON k.message_id=a.message_id AND k.reason='ok'
         JOIN agent_run r ON r.id=k.run_id AND r.output_message_id=a.message_id
            AND r.channel='knowledge' AND r.status='completed'
         JOIN message u ON u.id=r.input_message_id AND u.role='user'
            AND u.conversation_id=r.conversation_id
         JOIN message m ON m.id=a.message_id AND m.conversation_id=r.conversation_id
            AND m.role='assistant' AND m.ordinal=u.ordinal+1""",
    ):
        anchors = [
            list(r)
            for r in sql(db, "SELECT * FROM citation WHERE message_id=? ORDER BY claim_no", mid)
        ]
        verified += 1
        if state == "done":
            # Successfully erased answers retain their pre-cleanup audit seal.
            require(text == "" and not anchors)
            continue
        require(bool(text))
        # Missing anchors after registration are recoverable. Contradictory
        # evidence is not. Never reconstruct a missing quote or rewrite a seal.
        require(
            len(anchors) <= count
            and all(a[2] <= count and a[3] == origin and a[4] == generation for a in anchors)
        )
        if len(anchors) == count:
            require(seal == checksum([mid, rid, "ok", text, anchors]))
    require(verified == total)
    return expected


def erase(db: Connection, did: str, vid: str, batch: int) -> None:
    require(
        bool(
            row(
                db,
                """SELECT 1 FROM document_version v JOIN withdrawn_version w ON w.version_id=v.id
         JOIN document d ON d.id=v.document_id
         WHERE v.id=? AND v.document_id=? AND d.active_version_id IS NOT v.id AND v.document_version<?""",
                vid,
                did,
                batch,
            )
        )
    )
    jobs = (
        sql(
            db,
            """SELECT generation FROM cleanup_job WHERE document_id=? AND version_id=? AND batch=?
        AND state='running' ORDER BY generation""",
            did,
            vid,
            batch,
        )
        .scalars()
        .all()
    )
    generations = (
        sql(
            db,
            """SELECT generation FROM index_generation WHERE document_id=? AND version_id=?
        ORDER BY generation""",
            did,
            vid,
        )
        .scalars()
        .all()
    )
    require(jobs == [0, *generations])
    # The immutable origin survives missing citation rows. Never follow a corrupted
    # anchor into an unrelated message. The seal stays as a non-readable audit hash.
    require(
        not row(
            db,
            """SELECT 1 FROM citation c LEFT JOIN answer_origin a ON a.message_id=c.message_id
        WHERE (c.version_id=? OR a.version_id=?) AND a.version_id IS NOT c.version_id""",
            vid,
            vid,
        )
    )
    count = check_outputs(db, vid)
    require(
        sql(
            db,
            """UPDATE message SET text='' WHERE role='assistant' AND id IN
        (SELECT message_id FROM answer_origin WHERE version_id=?)""",
            vid,
        ).rowcount
        == count
    )
    copied = sql(
        db,
        """INSERT INTO citation_shell(id,message_id,claim_no,version_id,generation,chunk_id,ordinal,start,end,text_sha256)
        SELECT id,message_id,claim_no,version_id,generation,chunk_id,ordinal,start,end,text_sha256
        FROM citation WHERE version_id=?""",
        vid,
    )
    require(sql(db, "DELETE FROM citation WHERE version_id=?", vid).rowcount == copied.rowcount)
    for generation in generations:
        sql(db, "DELETE FROM index_entry WHERE version_id=? AND generation=?", vid, generation)
    sql(db, "DELETE FROM chunk WHERE document_id=? AND version_id=?", did, vid)
    sql(db, "DELETE FROM document_original WHERE document_id=? AND version_id=?", did, vid)
    for table in ("document_original", "chunk", "index_entry", "citation"):
        require(not row(db, f"SELECT 1 FROM {table} WHERE version_id=?", vid))
    require(
        not row(
            db,
            """SELECT 1 FROM message m JOIN answer_origin a ON a.message_id=m.id
         WHERE a.version_id=? AND m.text!=''""",
            vid,
        )
    )


def process_one(engine: Engine) -> bool:
    with transaction(engine, True) as db:
        job = row(
            db,
            """SELECT document_id,version_id,batch FROM cleanup_job
             WHERE state='pending' ORDER BY rowid LIMIT 1""",
        )
        if not job:
            return False
        did, vid, batch = job.values()
        changed = sql(
            db,
            """UPDATE cleanup_job SET state='running',attempts=attempts+1
            WHERE version_id=? AND state='pending'""",
            vid,
        ).rowcount
        try:
            with db.begin_nested():
                erase(db, did, vid, batch)
        except SQLAlchemyError, Incomplete:
            state, error = "failed", "CLEANUP_FAILED"
        else:
            state, error = "done", None
        require(
            changed > 0
            and sql(
                db,
                """UPDATE cleanup_job SET state=?,error=?
              WHERE version_id=? AND state='running'""",
                state,
                error,
                vid,
            ).rowcount
            == changed
        )
        return True


def sweep(engine: Engine) -> None:
    with transaction(engine) as db:
        if not row(db, "SELECT 1 FROM cleanup_job WHERE state='pending' LIMIT 1"):
            return
    for _ in range(8):
        if not process_one(engine):
            return
