"""V1.4 policy-analysis assistant: tool-read evidence, simulated model candidates, verification."""

import asyncio
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from conftest import login
from test_document_api import SEEDS, UPGRADED
from test_retrieval import release

pytest.importorskip("qdrant_client", reason="optional hybrid dependency group")
pytest.importorskip("langgraph", reason="optional policy dependency group")

from workmate import intern_api, intern_embeddings, intern_flow, intern_model, intern_retrieval
from workmate.db import transaction
from workmate.intern_embeddings import BailianEmbedding, simulated_embedding_transport
from workmate.main import create_app
from workmate.provider import MockProvider
from workmate.store import Problem, sql

BASE = "/api/v1/conversations"
QUESTION = "电脑用满三年就自动批准吗"
UNSUPPORTED = "差旅制度适用范围是什么？"


def start(client, question=QUESTION, key="agent-case"):
    cid = client.post(BASE, json={}).json()["id"]
    root = f"{BASE}/{cid}/policy-agent-runs"
    response = client.post(root, json={"question": question}, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    return root + "/" + response.json()["id"]


def settle(client, path, timeout=10):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        response = client.get(path)
        assert response.status_code == 200, response.text
        data = response.json()
        if data["status"] != "running":
            return data
        time.sleep(0.01)
    raise AssertionError("policy-agent run did not settle")


def events(client, path):
    response = client.get(path + "/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert frames[-1].get("status") in ("completed", "stopped")
    return frames[:-1], frames[-1]


def docx(app):
    return release(
        app,
        raw=(SEEDS / "terminal_policy.docx").read_bytes(),
        filename="终端设备管理办法.docx",
    )


def generation(app, document_id):
    with transaction(app.state.engine) as db:
        return sql(
            db, "SELECT generation FROM publication WHERE document_id=?", document_id
        ).scalar_one()


def msg(call=None, content=None, finish="stop"):
    if call is None:
        message = {"role": "assistant", "content": content}
    else:
        name, args, ident = call
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": ident,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        }
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": intern_model.MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        },
    )


def tool_messages(body):
    """Map prior assistant tool_call IDs to names, returning (names, results)."""

    names = {}
    results = {}
    for message in body["messages"]:
        if message["role"] == "assistant":
            for call in message.get("tool_calls", []):
                names[call["id"]] = call["function"]["name"]
        elif message["role"] == "tool":
            assert message["tool_call_id"] in names
            results[names[message["tool_call_id"]]] = json.loads(message["content"])
    return names, results


def install(app, *, transport=None, embedder=None):
    model = None
    if transport is not None:
        model = intern_model.OpenAICompatibleToolModel(transport)
    intern_api.install_intern(app, embedder=embedder, model=model)


def test_default_docx_loop_messages_locations_and_no_writes(app, client):
    seen = []
    base = intern_model.simulated_transport()

    def capture(request):
        body = json.loads(request.content)
        seen.append(body)
        return base.handle_request(request)

    install(app, transport=httpx2.MockTransport(capture))
    receipt = docx(app)
    with client:
        assert client.get("/api/v1/me").json()["policy_agent"] == {
            "label": "制度分析助手（离线模拟）",
            "strategy": "question-vector+bm25+rrf+top5-rerank",
        }
        path = start(client)
        result = settle(client, path)
        steps, settled = events(client, path)
        assert settled == {"status": "completed"}
        assert result["status"] == "completed"
        assert result["calls"] == 2 and result["model_calls"] == 3
        assert len(result["facts"]) == 7
        assert result["facts"][1]["value"] == result["facts"][-1]["value"] == 36
        assert result["facts"][1]["location"] == {
            "format": "docx",
            "table": 1,
            "row": 2,
            "column": 2,
        }
        assert result["embedding"]["dimension"] == 1024
        assert result["embedding"]["collection"] == intern_retrieval.COLLECTION
        assert result["embedding"]["strategy"] == intern_retrieval.STRATEGY
        assert result["retrieval"]["embedding"]["dimension"] == 1024
        assert [step["node"] for step in steps] == [
            "permission",
            "model",
            "hybrid_search",
            "model",
            "read_policy_evidence",
            "model",
            "candidate",
            "verify",
        ]
        assert len(seen) == 3
        for body in seen:
            assert {item["function"]["name"] for item in body["tools"]} == intern_flow.TOOL_NAMES
        assert [message["role"] for message in seen[0]["messages"]] == ["system", "user"]
        assert seen[0]["messages"][1]["content"] == QUESTION
        names, results = tool_messages(seen[1])
        assert names == {"call_search_1": "hybrid_search"}
        assert list(results) == ["hybrid_search"]
        assert results["hybrid_search"]["version_id"] == receipt["version_id"]
        names, results = tool_messages(seen[2])
        assert list(names.values()) == ["hybrid_search", "read_policy_evidence"]
        evidence = results["read_policy_evidence"]
        assert set(evidence) >= {"text", "blocks", "chunks", "version_id", "generation"}
        assert {"candidate", "facts"}.isdisjoint(evidence)
        assert "本办法适用于" in evidence["text"]
        assert any(block["text"] == result["facts"][0]["quote"] for block in evidence["blocks"])
        assert result["embedding_usage"]["requests"] == 2
        assert result["embedding_usage"]["total_tokens"] > 0
        assert "policy_facts" not in {item["function"]["name"] for item in seen[0]["tools"]}
        assert all("48 个日历月" not in json.dumps(body, ensure_ascii=False) for body in seen)
        opened = client.get(path + "/source/1").json()
        assert opened["quote"] == result["facts"][1]["quote"]
        assert opened["location"] == result["facts"][1]["location"]
        with transaction(app.state.engine) as db:
            assert sql(db, "SELECT count(*) FROM agent_run").scalar_one() == 0
            assert sql(db, "SELECT count(*) FROM message").scalar_one() == 0


def test_model_cannot_substitute_the_search_query(app, client):
    base = intern_model.simulated_transport()
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        response = base.handle_request(request)
        if len(calls) == 1:
            data = json.loads(response.content)
            arguments = json.dumps({"query": QUESTION}, ensure_ascii=False)
            data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = arguments
            return httpx2.Response(200, json=data)
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        result = settle(client, start(client, UNSUPPORTED, "substitute-query"))
        assert result["status"] == "stopped"
        assert result["reason"] == "query_mismatch"
        assert result["calls"] == 0 and not result.get("facts")
        assert len(calls) == 1


def test_read_evidence_requires_a_successful_search_and_matching_generation(app, client):
    receipt = docx(app)
    generation_number = generation(app, receipt["document_id"])

    def handler(request):
        del request
        return msg(
            (
                "read_policy_evidence",
                {"version_id": receipt["version_id"], "generation": generation_number},
                "call_evidence_first",
            ),
            finish="tool_calls",
        )

    install(app, transport=httpx2.MockTransport(handler))
    with client:
        result = settle(client, start(client, key="evidence-without-search"))
        assert result["status"] == "stopped"
        assert result["reason"] == "search_required"
        assert result["calls"] == 0 and not result.get("facts")


def test_finish_reason_length_is_never_adopted(app, client):
    base = intern_model.simulated_transport()
    responses = []

    def handler(request):
        response = base.handle_request(request)
        data = json.loads(response.content)
        responses.append(data)
        if len(responses) == 3:
            content = json.loads(data["choices"][0]["message"]["content"])
            assert len(content["facts"]) == 7
            data["choices"][0]["finish_reason"] = "length"
            return httpx2.Response(200, json=data)
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        result = settle(client, start(client, key="finish-length"))
        assert result["status"] == "stopped"
        assert result["reason"] == "unfinished_model_reply"
        assert not result.get("facts")
        assert result["calls"] == 2
        assert result["model_calls"] == 3


def test_message_refusal_is_rejected_even_with_stopped_json(app, client):
    base = intern_model.simulated_transport()
    responses = []

    def handler(request):
        response = base.handle_request(request)
        data = json.loads(response.content)
        responses.append(data)
        if len(responses) == 3:
            message = data["choices"][0]["message"]
            assert len(json.loads(message["content"])["facts"]) == 7
            assert data["choices"][0]["finish_reason"] == "stop"
            message["refusal"] = "I cannot comply"
            return httpx2.Response(200, json=data)
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        result = settle(client, start(client, key="explicit-refusal"))
        assert result["status"] == "stopped"
        assert result["reason"] == "model_refused"
        assert result["calls"] == 2 and result["model_calls"] == 3
        assert not result.get("facts")


def test_legal_different_readonly_tool_choices_are_allowed(app, client):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        n = len(calls)
        if n == 1:
            return msg(
                ("hybrid_search", {"query": QUESTION}, "call_search_1"),
                finish="tool_calls",
            )
        _names, results = tool_messages(body)
        if n == 2:
            return msg(
                ("normalize_asset", {"phrase": "办公笔记本"}, "call_normalize_1"),
                finish="tool_calls",
            )
        if n == 3:
            return msg(
                ("calendar_months", {"phrase": "满 36 个日历月"}, "call_calendar_1"),
                finish="tool_calls",
            )
        if n == 4:
            search = results["hybrid_search"]
            return msg(
                (
                    "read_policy_evidence",
                    {"version_id": search["version_id"], "generation": search["generation"]},
                    "call_evidence_1",
                ),
                finish="tool_calls",
            )
        candidate = intern_model._candidate_from_evidence(results["read_policy_evidence"])
        assert candidate is not None
        return msg(content=json.dumps(candidate, ensure_ascii=False))

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        path = start(client, key="alternate-tools")
        result = settle(client, path)
        assert result["status"] == "completed"
        assert result["calls"] == 4 and result["model_calls"] == 5
        assert len(result["facts"]) == 7
        steps, _ = events(client, path)
        nodes = [step["node"] for step in steps]
        assert nodes.count("normalize_asset") == nodes.count("calendar_months") == 1


def test_model_only_receives_current_authorized_candidates(app, client):
    base = intern_model.simulated_transport()
    seen = []

    def capture(request):
        seen.append(json.loads(request.content))
        return base.handle_request(request)

    docx(app)
    release(app, raw=UPGRADED, scope="south", filename="南区终端制度.md")
    install(app, transport=httpx2.MockTransport(capture))
    with client:
        result = settle(client, start(client, key="authorized-candidates"))
        assert result["status"] == "completed"
        assert result["facts"][1]["value"] == 36
        serialized = json.dumps(seen, ensure_ascii=False)
        assert "48 个日历月" not in serialized and "四年" not in serialized


def test_question_text_enters_serialized_embedding_request_and_space_is_separate(app, client):
    seen = []
    base = simulated_embedding_transport()

    def capture(request):
        seen.append(json.loads(request.content))
        return base.handle_request(request)

    embedder = BailianEmbedding(httpx2.MockTransport(capture))
    install(app, embedder=embedder)
    docx(app)
    with client:
        result = settle(client, start(client, key="question-embedding"))
        assert result["status"] == "completed"
        assert any(body["input"] == [QUESTION] for body in seen)
        assert any(len(body["input"]) == 4 for body in seen)
        assert all(
            body["model"] == "qwen3.7-text-embedding"
            and body["dimensions"] == 1024
            and body["encoding_format"] == "float"
            for body in seen
        )
        assert result["embedding"]["dimension"] == 1024
        assert result["embedding"]["label"] == embedder.label
        assert result["embedding"]["collection"] != "workmate_hybrid_v1"
        assert result["embedding_usage"]["requests"] == len(seen)


def test_switch_36_to_48_updates_source_evidence_and_index(app, client):
    from test_lifecycle import prepare
    from test_publication import confirm, endpoint

    install(app)
    c, one, two, _old, _ack, body = prepare(app)
    with client:
        first = settle(client, start(client, key="before-switch"))
        assert first["facts"][1]["value"] == first["facts"][-1]["value"] == 36
        assert first["retrieval"]["revision"] == one["revision"]
        assert confirm(c, endpoint(two), body).status_code == 201
        path2 = start(client, key="after-switch")
        second = settle(client, path2)
        assert second["facts"][1]["value"] == second["facts"][-1]["value"] == 48
        assert second["retrieval"]["version_id"] == two["version_id"]
        assert second["retrieval"]["revision"] == two["revision"]
        assert "48 个日历月" in client.get(path2 + "/source/1").text


def test_wrong_cited_candidate_is_refused(app, client):
    base = intern_model.simulated_transport()
    responses = []

    def handler(request):
        response = base.handle_request(request)
        data = json.loads(response.content)
        responses.append(data)
        if len(responses) == 3:
            message = data["choices"][0]["message"]
            candidate = json.loads(message["content"])
            candidate["facts"][0]["quote"] += "（被模型改写）"
            message["content"] = json.dumps(candidate, ensure_ascii=False)
            return httpx2.Response(200, json=data)
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        result = settle(client, start(client, key="wrong-quote"))
        assert result["status"] == "stopped"
        assert result["reason"] == "invalid_candidate"
        assert not result.get("facts")


def test_read_permission_is_rechecked_before_the_next_tool_result(app, client):
    base = intern_model.simulated_transport()
    responses = []

    def handler(request):
        response = base.handle_request(request)
        data = json.loads(response.content)
        responses.append(data)
        if len(responses) == 2:
            with transaction(app.state.engine, True) as db:
                sql(db, "DELETE FROM read_scope WHERE employee_id='lin'")
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        path = start(client, key="revoke-after-search")
        until = time.monotonic() + 5
        while (
            time.monotonic() < until
            and next(iter(app.state.intern_jobs.values())).flow.status == "running"
        ):
            time.sleep(0.01)
        job = next(iter(app.state.intern_jobs.values()))
        assert job.flow.status == "stopped"
        assert not job.flow.facts
        assert client.get(path).status_code in (401, 404)


def test_unsupported_question_is_refused_without_facts(app, client):
    install(app)
    docx(app)
    with client:
        result = settle(client, start(client, UNSUPPORTED, "unsupported-original"))
        assert result["status"] == "stopped"
        assert result["reason"] == "low_relevance"
        assert result["calls"] == 1 and not result.get("facts")


def test_pdf_page_locations_are_returned_from_the_same_policy_source(app, client):
    install(app)
    release(
        app,
        raw=(SEEDS / "terminal_policy.pdf").read_bytes(),
        filename="终端设备管理办法.pdf",
    )
    with client:
        path = start(client, key="pdf-locations")
        result = settle(client, path)
        assert result["status"] == "completed"
        assert result["format"] == "pdf" and len(result["facts"]) == 7
        assert all(fact["location"]["format"] == "pdf" for fact in result["facts"])
        opened = client.get(path + "/source/0").json()
        assert opened["format"] == "pdf" and opened["location"]["page"] >= 1


def test_unknown_tool_and_tool_limit_are_refused(app, client):
    install(
        app,
        transport=httpx2.MockTransport(
            lambda request: msg(
                ("delete_policy", {}, "call_unknown"),
                finish="tool_calls",
            )
        ),
    )
    docx(app)
    with client:
        result = settle(client, start(client, key="unknown-tool"))
        assert result["status"] == "stopped"
        assert result["reason"] == "invalid_tool"
        assert result["calls"] == 0 and not result.get("facts")

    # A fresh app avoids the installed-model closure from the previous call.
    with tempfile.TemporaryDirectory(prefix="wm-v13-limit-") as temporary:
        config = Config("alembic.ini")
        config.attributes["database"] = Path(temporary) / "limit.db"
        command.upgrade(config, "head")
        limited = create_app(Path(temporary) / "limit.db", MockProvider())

        def repeat(request):
            count = json.loads(request.content)["messages"]
            turn = sum(message["role"] == "assistant" for message in count)
            return msg(
                ("normalize_asset", {"phrase": "办公笔记本"}, f"call_limit_{turn}"),
                finish="tool_calls",
            )

        install(limited, transport=httpx2.MockTransport(repeat))
        docx(limited)
        scoped = login(limited)
        with scoped:
            result = settle(scoped, start(scoped, key="limit-tools"))
            assert result["status"] == "stopped"
            assert result["reason"] == "invalid_tool"
            assert result["calls"] == 4 and result["model_calls"] == 5
        limited.state.intern_index.close()
        limited.state.engine.dispose()


def test_missing_or_conflicting_policy_never_creates_a_job(app, client):
    install(app)
    with client:
        cid = client.post(BASE, json={}).json()["id"]
        root = f"{BASE}/{cid}/policy-agent-runs"
        no_policy = client.post(
            root,
            json={"question": QUESTION},
            headers={"Idempotency-Key": "no-policy"},
        )
        assert no_policy.status_code == 404 and not app.state.intern_jobs
        docx(app)
        release(app, raw=UPGRADED, filename="另一份终端制度.md")
        conflicting = client.post(
            root,
            json={"question": QUESTION},
            headers={"Idempotency-Key": "conflicting-policy"},
        )
        assert conflicting.status_code == 404 and not app.state.intern_jobs


def test_same_key_concurrent_begin_gate_and_failure_release(app, client, monkeypatch):
    install(app)
    docx(app)
    entered, gate, lock, calls = Event(), Event(), Lock(), []
    original = intern_api.material

    def slow(engine, who, source=None):
        if source is None:
            with lock:
                calls.append(1)
                first = len(calls) == 1
            if first:
                entered.set()
                assert gate.wait(5)
            return original(engine, who)
        return original(engine, who, source)

    monkeypatch.setattr(intern_api, "material", slow)
    with client:
        cid = client.post(BASE, json={}).json()["id"]
        root = f"{BASE}/{cid}/policy-agent-runs"
        headers = {"Idempotency-Key": "same-gate"}
        with ThreadPoolExecutor(2) as pool:
            try:
                first = pool.submit(
                    lambda: client.post(root, json={"question": QUESTION}, headers=headers)
                )
                assert entered.wait(5)
                second = pool.submit(
                    lambda: client.post(root, json={"question": QUESTION}, headers=headers)
                )
                time.sleep(0.22)
                assert not second.done() and calls == [1]
                gate.set()
                one = first.result(timeout=10)
                two = second.result(timeout=10)
            finally:
                gate.set()
        assert one.status_code == two.status_code == 202
        assert one.json() == two.json()
        assert calls == [1] and len(app.state.intern_jobs) == 1
        settle(client, root + "/" + one.json()["id"])

        flag = {"fail": True}

        def flaky(engine, who, source=None):
            if source is None and flag["fail"]:
                flag["fail"] = False
                raise Problem(503, "TEMPORARY")
            return original(engine, who) if source is None else original(engine, who, source)

        monkeypatch.setattr(intern_api, "material", flaky)
        fail_headers = {"Idempotency-Key": "retry-after-failure"}
        assert (
            client.post(root, json={"question": QUESTION}, headers=fail_headers).status_code == 503
        )
        retried = client.post(root, json={"question": QUESTION}, headers=fail_headers)
        assert retried.status_code == 202


def test_candidate_requires_a_successful_raw_evidence_read(app, client):
    base = intern_model.simulated_transport()
    state = {"mode": "full", "count": 0}
    candidate = {}

    def handler(request):
        if state["mode"] == "full":
            return base.handle_request(request)
        state["count"] += 1
        if state["count"] == 1:
            return base.handle_request(request)
        return msg(content=json.dumps(candidate, ensure_ascii=False))

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        first = settle(client, start(client, key="full-for-candidate"))
        assert first["status"] == "completed"
        candidate = {
            "facts": [
                {
                    key: fact[key]
                    for key in (
                        "kind",
                        "operator",
                        "value",
                        "unit",
                        "version",
                        "start",
                        "end",
                        "quote",
                    )
                }
                for fact in first["facts"]
            ]
        }
        state.update(mode="skip-evidence", count=0)
        result = settle(client, start(client, key="skip-evidence"))
        assert result["status"] == "stopped"
        assert result["reason"] == "evidence_required"
        assert result["calls"] == 1 and result["model_calls"] == 2
        assert not result.get("facts")


def _embedding_reply(data):
    return httpx2.Response(
        200,
        json={
            "object": "list",
            "model": "qwen3.7-text-embedding",
            "data": data,
            "usage": {"prompt_tokens": 3, "total_tokens": 3},
        },
    )


def _embedding_call(data, action):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return _embedding_reply(data)

    async def go():
        embedder = BailianEmbedding(httpx2.MockTransport(handler))
        try:
            return await action(embedder)
        finally:
            await embedder.close()

    return asyncio.run(go()), seen


def test_embedding_response_is_reindexed_and_bad_or_missing_is_rejected():
    a = list(intern_embeddings._projection("甲"))
    b = list(intern_embeddings._projection("乙"))
    vectors, seen = _embedding_call(
        [
            {"object": "embedding", "index": 1, "embedding": b},
            {"object": "embedding", "index": 0, "embedding": a},
        ],
        lambda embedder: embedder.embed_documents(["甲", "乙"]),
    )
    assert vectors == (tuple(a), tuple(b))
    assert seen[0]["model"] == "qwen3.7-text-embedding"
    assert seen[0]["dimensions"] == 1024 and seen[0]["encoding_format"] == "float"

    with pytest.raises(ValueError):
        _embedding_call(
            [{"object": "embedding", "index": 0, "embedding": a}],
            lambda embedder: embedder.embed_documents(["甲", "乙"]),
        )
    with pytest.raises(ValueError):
        _embedding_call(
            [{"object": "embedding", "index": 0, "embedding": a[:-1]}],
            lambda embedder: embedder.embed_question("问题"),
        )


def test_system_prompt_has_field_contract_but_no_literal_target_values():
    for literal in ("办公笔记本", "影响工作", "待审批或已批准", "借用设备", "IT"):
        assert literal not in intern_flow.SYSTEM_PROMPT
    assert all(word in intern_flow.SYSTEM_PROMPT for word in ("kind", "operator"))


def test_simulated_candidate_does_not_reuse_server_extraction_generator(app, client, monkeypatch):
    from workmate import policy_rules

    def boom(*args, **kwargs):
        raise AssertionError("simulated model must not call server extraction")

    monkeypatch.setattr(policy_rules, "propose", boom)
    monkeypatch.setattr(policy_rules, "extract", boom)
    install(app)
    docx(app)
    with client:
        result = settle(client, start(client, key="independent-simulation"))
        assert result["status"] == "completed" and len(result["facts"]) == 7


def test_first_missing_usage_does_not_contaminate_the_next_task(app, client):
    base = simulated_embedding_transport()
    calls = {"n": 0}

    def missing_first(request):
        calls["n"] += 1
        response = base.handle_request(request)
        if calls["n"] == 1:
            data = json.loads(response.content)
            data.pop("usage", None)
            return httpx2.Response(200, json=data)
        return response

    install(app, embedder=BailianEmbedding(httpx2.MockTransport(missing_first)))
    docx(app)
    with client:
        first = settle(client, start(client, key="missing-usage-1"))
        assert first["status"] == "completed"
        assert first["embedding_usage"]["usage_known"] is False
        assert first["embedding_usage"]["requests"] == 2
        assert first["embedding_usage"]["total_tokens"] is None
        second = settle(client, start(client, key="missing-usage-2"))
        assert second["status"] == "completed"
        assert second["embedding_usage"]["usage_known"] is True
        assert second["embedding_usage"]["requests"] == 1
        assert second["embedding_usage"]["total_tokens"] > 0


def test_two_concurrent_flows_have_independent_embedding_counters(app, client):
    base = simulated_embedding_transport()
    seen = []

    class Slow(BailianEmbedding):
        async def _embed(self, texts):
            await asyncio.sleep(0.03)
            return await super()._embed(texts)

    def capture(request):
        seen.append(json.loads(request.content))
        return base.handle_request(request)

    install(app, embedder=Slow(httpx2.MockTransport(capture)))
    docx(app)
    with client:
        c1 = client.post(BASE, json={}).json()["id"]
        c2 = client.post(BASE, json={}).json()["id"]
        roots = [f"{BASE}/{cid}/policy-agent-runs" for cid in (c1, c2)]
        questions = (QUESTION, "设备用满三年就能直接换新吗？")

        def post(index):
            return client.post(
                roots[index],
                json={"question": questions[index]},
                headers={"Idempotency-Key": f"concurrent-{index}"},
            )

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(post, (0, 1)))
        assert [reply.status_code for reply in replies] == [202, 202]
        first = settle(client, roots[0] + "/" + replies[0].json()["id"])
        second = settle(client, roots[1] + "/" + replies[1].json()["id"])
        assert first["status"] == second["status"] == "completed"
        assert first["embedding_usage"]["requests"] + second["embedding_usage"]["requests"] == len(
            seen
        )
        assert max(
            first["embedding_usage"]["requests"], second["embedding_usage"]["requests"]
        ) < len(seen)


def test_raw_json_true_embedding_value_is_not_coerced_to_one():
    vector = list(intern_embeddings._projection("甲"))
    vector[0] = True
    with pytest.raises(ValueError):
        _embedding_call(
            [{"object": "embedding", "index": 0, "embedding": vector}],
            lambda embedder: embedder.embed_question("问题"),
        )


def test_embedding_307_counts_the_sent_request_with_unknown_usage(app, client):
    def redirect(request):
        return httpx2.Response(
            307,
            headers={
                "location": "https://ws-fictional.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/embeddings"
            },
        )

    install(app, embedder=BailianEmbedding(httpx2.MockTransport(redirect)))
    docx(app)
    with client:
        result = settle(client, start(client, key="embedding-307"))
        assert result["status"] == "stopped"
        assert result["embedding_usage"]["requests"] == 1
        assert result["embedding_usage"]["usage_known"] is False
        assert result["embedding_usage"]["total_tokens"] is None


def test_chat_response_model_name_must_match(app, client):
    base = intern_model.simulated_transport()
    responses = []

    def handler(request):
        response = base.handle_request(request)
        data = json.loads(response.content)
        responses.append(data)
        if len(responses) == 3:
            data["model"] = "unrelated-model"
            return httpx2.Response(200, json=data)
        return response

    install(app, transport=httpx2.MockTransport(handler))
    docx(app)
    with client:
        result = settle(client, start(client, key="unrelated-model"))
        assert result["status"] == "stopped"
        assert result["model_calls"] == 3 and not result.get("facts")
