"""Offline hybrid retrieval through the real dispatcher and citation proof."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

pytest.importorskip("qdrant_client", reason="optional hybrid dependency group")
from conftest import login
from test_document_api import RAW, REV, SEEDS, UPGRADED, post, versions
from test_lifecycle import remove, review
from test_policy_intent import Spy
from test_publication import build, confirm, endpoint, preview
from test_reliability import execute, snap, start
from test_retrieval import release

from workmate import evidence, hybrid, hybrid_contract, knowledge, retrieval
from workmate.db import transaction
from workmate.provider import Request
from workmate.runner import claim
from workmate.store import sql

QUESTION = "电脑用满三年就自动批准吗"
C5 = "领用日对应月份没有这一天，换机满期日怎么算，还要审核吗？"
I3 = "换机办法第三条的满期日按多少个日历月算？"
CALENDAR = "领用日加 {months} 个日历月为满期日。目标月份没有对应日期时取该月最后一天。"
FOREIGN_DEVICE = [
    "公司采购制度的适用范围是什么？",
    "差旅管理办法第一条的适用范围是什么？",
    "考勤制度第三条规定了什么？",
    "电脑换机条件是什么，出差补贴多少？",
]
NETWORK_EXTRA = "内网自查第一步是什么，出差补贴多少？"


@pytest.fixture
def hybrid_app(app):
    hybrid.install_hybrid(app)
    yield app
    app.state.hybrid_index.close()


def ask(app, client, text=QUESTION, key="hybrid-demo", mode="hybrid"):
    cid = client.post(
        "/api/v1/conversations", json={}, headers={"Idempotency-Key": "conversation-" + key}
    ).json()["id"]
    path = f"/api/v1/conversations/{cid}/messages"
    body = {"text": text, "client_message_id": key}
    if mode is not None:
        body["mode"] = mode
    reply = client.post(path, json=body, headers={"Idempotency-Key": key})
    assert reply.status_code == 202
    rid = reply.json()["run_id"]
    claimed, messages = claim(
        app.state.engine, app.state.identity, app.state.runner.rag, mode == "hybrid"
    )
    assert claimed == rid
    asyncio.run(
        app.state.runner.execute(rid, Request(messages, app.state.identity[2], asyncio.Event()))
    )
    assert client.get("/api/v1/runs/" + rid).json()["status"] == "completed"
    return client.get(path).json()["items"][-1], cid


def test_pdf_hybrid_answer_cites_original_pages(app, client, hybrid_app):
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    receipt = release(app, raw=raw, filename="终端设备管理办法.pdf")
    me = client.get("/api/v1/me").json()
    assert me["hybrid_search"]["label"] == "离线混合检索"
    assert "rrf+rerank" in me["hybrid_search"]["strategy"]
    reply, cid = ask(app, client)
    assert reply["hybrid"] is True and reply["retrieval_strategy"] == hybrid_contract.STRATEGY
    assert len(reply["citations"]) == 7
    assert "借用设备不适用" in reply["text"] and "IT 审核" in reply["text"]
    assert "不判断" not in reply["text"] or "不能据此保证换机" in reply["text"]
    for card in reply["citations"]:
        assert card["format"] == "pdf"
        assert card["version_id"] == receipt["version_id"]
        opened = client.get("/api/v1/citations/" + card["id"])
        assert opened.status_code == 200
        source = opened.json()
        assert source["format"] == "pdf"
        assert source["location"]["format"] == "pdf"
        assert source["location"]["page"] >= 1
        assert source["text"][source["start"] : source["end"]] in reply["text"]
    assert client.get(f"/api/v1/conversations/{cid}/messages").status_code == 200


def test_hybrid_mode_is_opt_in(app, client):
    cid = client.post("/api/v1/conversations", json={}).json()["id"]
    reply = client.post(
        f"/api/v1/conversations/{cid}/messages",
        json={"text": QUESTION, "client_message_id": "not-installed", "mode": "hybrid"},
    )
    assert reply.status_code == 404


def test_docx_hybrid_answer_returns_table_and_paragraph_locations(app, client, hybrid_app):
    pytest.importorskip("docx")
    raw = (SEEDS / "terminal_policy.docx").read_bytes()
    release(app, raw=raw, filename="终端设备管理办法.docx")
    reply, _ = ask(app, client, key="hybrid-docx")
    assert len(reply["citations"]) == 7
    locations = []
    for card in reply["citations"]:
        opened = client.get("/api/v1/citations/" + card["id"])
        assert opened.status_code == 200
        source = opened.json()
        assert source["format"] == "docx" and source["location"]["format"] == "docx"
        locations.append(source["location"])
    assert any("table" in item and "row" in item and "column" in item for item in locations)
    assert any("paragraph" in item for item in locations)


def test_visible_dev_entry_is_fixed_without_accepting_unbacked():
    labels = json.loads((Path(__file__).resolve().parents[2] / "evals/dev/cases.json").read_text())
    positive = [case for case in labels["cases"] if case["answerable"]]
    assert len(positive) == 17
    assert all(retrieval.topic(case["question"]) != "unsupported" for case in positive)
    assert all(
        retrieval.topic(case["question"]) == "unsupported"
        for case in labels["cases"]
        if case["category"] == "无依据"
    )
    assert retrieval.topic(QUESTION) == "device"


def test_hybrid_withdraw_clears_index_and_old_evidence(app, client, hybrid_app):
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    receipt = release(app, raw=raw, filename="终端设备管理办法.pdf")
    reply, _ = ask(app, client, key="hybrid-before-withdraw")
    assert reply["citations"]
    it = login(app, "it_north")
    assert remove(it, receipt, review(it, receipt)).status_code == 202
    after, _ = ask(app, client, key="hybrid-after-withdraw")
    assert app.state.hybrid_index.signature is None
    assert after["citations"] == []
    assert after["text"] == evidence.REFUSALS["no_evidence"]
    assert client.get("/api/v1/citations/" + reply["citations"][0]["id"]).status_code == 404


def test_hybrid_switch_rebuilds_and_hides_old_answer(app, client, hybrid_app):
    receipt = release(app, raw=RAW)
    first, old_cid = ask(app, client, "电脑换机年限是多少？", "hybrid-v1")
    assert "36 个日历月" in first["text"]
    assert {card["version_id"] for card in first["citations"]} == {receipt["version_id"]}
    it = login(app, "it_north")
    revised = post(
        it,
        versions(receipt),
        {**REV, "expected_version": 2},
        UPGRADED,
        key="hybrid-v2",
    )
    assert revised.status_code == 201
    two = revised.json()
    path = endpoint(two)
    assert build(it, path, 3, "hybrid-build").status_code == 201
    body = dict(preview(it, path)["replacement"], confirm=True)
    assert confirm(it, path, body, key="hybrid-publish").status_code == 201
    second, _ = ask(app, client, "电脑换机年限是多少？", "hybrid-v2-question")
    assert "48 个日历月" in second["text"] and "36 个日历月" not in second["text"]
    assert {card["version_id"] for card in second["citations"]} == {two["version_id"]}
    old = client.get(f"/api/v1/conversations/{old_cid}/messages").json()["items"][-1]
    assert old["citations"] == [] and old["text"] == evidence.DENIED
    assert client.get("/api/v1/citations/" + first["citations"][0]["id"]).status_code == 404


def test_hybrid_rebuilds_after_local_index_loss(app, client, hybrid_app):
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    release(app, raw=raw, filename="终端设备管理办法.pdf")
    first, _ = ask(app, client, key="hybrid-before-clear")
    assert first["citations"]
    app.state.hybrid_index.clear()
    second, _ = ask(app, client, key="hybrid-after-clear")
    assert second["citations"] and "IT 审核" in second["text"]


def test_hybrid_broken_index_is_refused_not_reused(app, client, hybrid_app, monkeypatch):
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    release(app, raw=raw, filename="终端设备管理办法.pdf")
    ask(app, client, key="hybrid-good")

    def broken(*args, **kwargs):
        raise RuntimeError("index lost")

    monkeypatch.setattr(hybrid.HybridIndex, "vector_scores", broken)
    reply, _ = ask(app, client, key="hybrid-broken")
    assert reply["citations"] == []
    assert reply["text"] == evidence.REFUSALS["unavailable"]


def test_hybrid_commit_rechecks_grant_after_proposal(app, client, hybrid_app, monkeypatch):
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    release(app, raw=raw, filename="终端设备管理办法.pdf")
    original = hybrid.propose

    def revoke(engine, owner, selection, question):
        draft = original(engine, owner, selection, question)
        with transaction(app.state.engine, True) as db:
            sql(db, "DELETE FROM read_scope WHERE employee_id='lin'")
        return draft

    monkeypatch.setattr(hybrid, "propose", revoke)
    try:
        reply, _ = ask(app, client, key="hybrid-grant-revoked")
    finally:
        with transaction(app.state.engine, True) as db:
            sql(db, "INSERT OR IGNORE INTO read_scope VALUES('lin','north')")
    assert reply["citations"] == []
    assert reply["text"] == evidence.REFUSALS["no_evidence"]


def test_foreign_policy_questions_are_unbound_at_shared_route():
    for question in FOREIGN_DEVICE + [NETWORK_EXTRA]:
        assert retrieval.topic(question) == "unsupported"
        assert retrieval.requires_evidence(question)
    assert retrieval.topic("内网反馈时可以提供验证码吗？") == "network"
    assert retrieval.topic("满期日怎么算") == "device"
    assert retrieval.requires_evidence("满期日怎么算")


def test_foreign_questions_refused_at_ordinary_entry(app, client):
    release(app, RAW)
    release(app, (SEEDS / "intranet.txt").read_bytes(), category="guide", filename="内网.txt")
    cid = client.post(
        "/api/v1/conversations", json={}, headers={"Idempotency-Key": "ordinary-foreign"}
    ).json()["id"]
    url = f"/api/v1/conversations/{cid}/messages"
    for n, question in enumerate([*FOREIGN_DEVICE, NETWORK_EXTRA]):
        spy = Spy()
        rid = start(client, url, question, f"ordinary-foreign-{n}")
        execute(app, spy)
        reply = client.get(url).json()["items"][-1]
        state = snap(client, rid)
        assert reply["citations"] == []
        assert reply["text"] == evidence.REFUSALS["low_relevance"]
        assert reply["channel"] == "knowledge"
        assert state["channel"] == "knowledge" and state["attempts"] == 0
        assert spy.requests == []


def test_foreign_questions_refused_at_hybrid_entry(app, client, hybrid_app):
    release(app, raw=(SEEDS / "terminal_policy.pdf").read_bytes(), filename="终端设备管理办法.pdf")
    for n, question in enumerate(FOREIGN_DEVICE):
        reply, _ = ask(app, client, question, key=f"hybrid-foreign-{n}")
        state = snap(client, reply["run_id"])
        assert reply["citations"] == []
        assert reply["text"] == evidence.REFUSALS["low_relevance"]
        assert reply["hybrid"] is True
        assert state["channel"] == "knowledge" and state["attempts"] == 0


def test_network_cross_topic_refused_but_normal_feedback_question_kept(app, client, hybrid_app):
    release(app, RAW)
    release(app, (SEEDS / "intranet.txt").read_bytes(), category="guide", filename="内网.txt")
    bad, _ = ask(app, client, NETWORK_EXTRA, key="hybrid-network-foreign")
    state = snap(client, bad["run_id"])
    assert bad["citations"] == []
    assert bad["text"] == evidence.REFUSALS["low_relevance"]
    assert state["channel"] == "knowledge" and state["attempts"] == 0
    good, _ = ask(app, client, "内网反馈时可以提供验证码吗？", key="hybrid-network-good")
    assert len(good["citations"]) == 3
    assert "验证码" in good["text"]
    assert snap(client, good["run_id"])["attempts"] == 0


@pytest.mark.parametrize(("raw", "months"), [(RAW, 36), (UPGRADED, 48)])
def test_calendar_third_article_through_ordinary_and_hybrid_entries(
    app, client, hybrid_app, raw, months
):
    release(app, raw=raw)
    for mode in (None, "hybrid"):
        for n, question in enumerate((C5, I3)):
            reply, _ = ask(
                app,
                client,
                question,
                key=f"calendar-{months}-{mode or 'plain'}-{n}",
                mode=mode,
            )
            assert len(reply["citations"]) == 5
            source = client.get("/api/v1/citations/" + reply["citations"][-1]["id"]).json()
            quote = source["text"][source["start"] : source["end"]]
            assert source["claim_no"] == 5 and source["heading"] == "第三条 年限计算"
            assert quote == CALENDAR.format(months=months)
            assert quote in reply["text"]
            assert f"{months} 个日历月" in reply["text"]
            if months == 48:
                assert "36 个日历月" not in reply["text"]
            if question == C5:
                assert "IT 审核" in reply["text"]
            assert snap(client, reply["run_id"])["attempts"] == 0


@pytest.mark.parametrize("question", (C5, I3))
def test_calendar_legacy_four_claim_answer_remains_verifiable(app, question):
    release(app, RAW)
    selection = retrieval.retrieve(app.state.engine, "lin", question)
    assert selection.reason == "ok"
    legacy = evidence.sections(selection)
    current = evidence.sections(selection, question)
    assert legacy and len(legacy) == 4
    assert current and len(current) == 5

    def anchors(required):
        rows = []
        for n, (hit, quote) in enumerate(required, 1):
            start = hit.text.index(quote)
            rows.append(
                [
                    "citation",
                    "message",
                    n,
                    hit.vid,
                    hit.generation,
                    hit.chunk_id,
                    hit.ordinal,
                    start,
                    start + len(quote),
                    sha256(hit.text.encode()).hexdigest(),
                ]
            )
        return rows

    with transaction(app.state.engine) as db:
        old = {"query": question, "reason": "ok", "text": evidence.render("device", legacy)}
        new = {"query": question, "reason": "ok", "text": evidence.render("device", current)}
        assert knowledge.original_proof(db, "lin", old, anchors(legacy))
        assert knowledge.original_proof(db, "lin", new, anchors(current))
        assert not knowledge.original_proof(
            db, "lin", {"query": question, "reason": "ok", "text": "tampered"}, anchors(current)
        )


def test_calendar_missing_third_article_refuses_and_ordinary_question_kept(app):
    release(app, RAW)
    selection = retrieval.retrieve(app.state.engine, "lin", C5)
    assert selection.reason == "ok"
    partial = replace(selection, hits=tuple(hit for hit in selection.hits if hit.ordinal != 4))
    draft = evidence.propose(partial, C5)
    reason, text = evidence.verify(partial, draft, question=C5, include_calendar=True)
    assert reason == "insufficient" and text == evidence.REFUSALS["insufficient"]
    normal = retrieval.retrieve(app.state.engine, "lin", "电脑用了三年就一定能换吗？")
    assert len(evidence.sections(normal, "电脑用了三年就一定能换吗？")) == 4
    assert len(evidence.propose(normal, "电脑用了三年就一定能换吗？")) == 4
    assert (
        evidence.verify(
            normal,
            evidence.propose(normal, "电脑用了三年就一定能换吗？"),
            question="电脑用了三年就一定能换吗？",
            include_calendar=True,
        )[0]
        == "ok"
    )


@pytest.mark.parametrize(
    ("filename", "months"),
    [("terminal_policy.pdf", 36), ("terminal_policy_48.pdf", 48)],
)
def test_pdf_calendar_question_selects_third_article_with_original_location(
    app, client, hybrid_app, filename, months
):
    raw = (SEEDS / filename).read_bytes()
    release(app, raw=raw, filename="终端设备管理办法.pdf")
    reply, _ = ask(app, client, C5, key=f"pdf-calendar-{months}")
    assert len(reply["citations"]) == 7 and "IT 审核" in reply["text"]
    found = False
    for card in reply["citations"]:
        source = client.get("/api/v1/citations/" + card["id"]).json()
        quote = source["text"][source["start"] : source["end"]]
        if "目标月份没有对应日期时取该月最后一天" in quote:
            found = True
            assert quote == CALENDAR.format(months=months)
            assert source["location"]["format"] == "pdf" and source["location"]["page"] >= 1
    assert found


def test_missing_third_article_refuses_at_hybrid_entry(app, client, hybrid_app):
    raw = RAW.decode().split("## 第三条 年限计算")[0].encode()
    release(app, raw=raw)
    reply, _ = ask(app, client, C5, key="hybrid-missing-calendar")
    assert reply["citations"] == []
    assert reply["text"] == evidence.REFUSALS["insufficient"]
    assert snap(client, reply["run_id"])["attempts"] == 0
