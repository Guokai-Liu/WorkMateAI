"""Reproducible V1.4 small fictional case set. Offline MockTransport only."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from alembic import command
from alembic.config import Config
from conftest import login
from test_document_api import SEEDS, UPGRADED
from test_policy_agent import events, settle, start
from test_retrieval import release

from workmate import intern_api
from workmate.main import create_app
from workmate.provider import MockProvider

EXPECTED_FIELDS = [
    ("scope", "requires", "办公笔记本"),
    ("age", ">=", 36),
    ("impact", "requires", "影响工作"),
    ("duplicate", "prohibits", "待审批或已批准"),
    ("loan", "excludes", "借用设备"),
    ("approval", "review", "IT"),
    ("calendar", "anniversary", 36),
]


def fields_correct(facts: list[dict]) -> bool:
    return len(facts) == len(EXPECTED_FIELDS) and all(
        (fact["kind"], fact["operator"], fact["value"]) == expected
        for fact, expected in zip(facts, EXPECTED_FIELDS, strict=True)
    )


def citations_correct(client, path: str, facts: list[dict]) -> bool:
    for index, fact in enumerate(facts):
        response = client.get(path + "/source/" + str(index))
        if response.status_code != 200:
            return False
        view = response.json()
        if view["quote"] != fact["quote"] or view["location"] != fact.get("location"):
            return False
    return True


def run(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    cases = json.loads((ROOT / "evals/v13/cases.json").read_text())["cases"]
    assert [case["id"] for case in cases] == ["PA1", "PA2", "PA3", "PA4", "PA5"]
    rows = []
    with tempfile.TemporaryDirectory(prefix="wm-v14-eval-") as temporary:
        db = Path(temporary) / "eval.db"
        config = Config("alembic.ini")
        config.attributes["database"] = db
        command.upgrade(config, "head")
        app = create_app(db, MockProvider())
        intern_api.install_intern(app)
        client = login(app)
        with client:
            release(
                app,
                raw=(SEEDS / "terminal_policy.docx").read_bytes(),
                filename="终端设备管理办法.docx",
            )
            for case in cases:
                row = {
                    "id": case["id"],
                    "kind": case["kind"],
                    "question": case["question"],
                    "expected": case["expect"],
                }
                if case["kind"] == "conflict":
                    # Add a second active north policy; the server's unique-policy
                    # admission must refuse before a job/HTTP model call exists.
                    release(app, raw=UPGRADED, filename="南区终端制度.md")
                    cid = client.post("/api/v1/conversations", json={}).json()["id"]
                    response = client.post(
                        f"/api/v1/conversations/{cid}/policy-agent-runs",
                        json={"question": case["question"]},
                        headers={"Idempotency-Key": "pa5-conflict"},
                    )
                    assert response.status_code == 404, response.text
                    row.update(
                        http_status=response.status_code,
                        refused=True,
                        recall_at_3=None,
                        fields_correct=None,
                        citations_correct=None,
                        tool_calls=None,
                        model_calls=None,
                        elapsed_ms=None,
                        usage=None,
                        embedding_usage=None,
                        embedding_usage_note=None,
                        evidence_read=None,
                    )
                    rows.append(row)
                    continue
                path = start(client, case["question"], case["id"].lower())
                result = settle(client, path)
                steps, _settled = events(client, path)
                refused = result["status"] != "completed"
                valid = result["status"] == "completed"
                ranked = (result.get("retrieval") or {}).get("ranked_ordinals") or []
                target = set(case["target_chunks"])
                recall = len(target & set(ranked)) / len(target) if valid and target else None
                facts = result.get("facts") or []
                table = any("table" in (fact.get("location") or {}) for fact in facts)
                tool_nodes = [
                    step["node"]
                    for step in steps
                    if step["node"]
                    in (
                        "hybrid_search",
                        "read_policy_evidence",
                        "normalize_asset",
                        "calendar_months",
                    )
                ]
                row.update(
                    http_status=200,
                    refused=refused,
                    reason=result.get("reason"),
                    target_chunks=case["target_chunks"],
                    ranked_ordinals=ranked,
                    recall_at_3=recall,
                    fields_correct=fields_correct(facts) if valid else None,
                    citations_correct=citations_correct(client, path, facts) if valid else None,
                    table_location=table if valid else None,
                    tool_calls=result["calls"],
                    model_calls=result["model_calls"],
                    elapsed_ms=result["elapsed_ms"],
                    usage=result["usage"],
                    usage_note=result["usage_note"],
                    embedding_usage=result.get("embedding_usage"),
                    embedding_usage_note=result.get("embedding_usage_note"),
                    evidence_read=any(
                        step["node"] == "read_policy_evidence" and step["outcome"] == "ok"
                        for step in steps
                    ),
                    tool_nodes=tool_nodes,
                    embedding=result["embedding"],
                    working_source=result.get("revision"),
                )
                rows.append(row)
                print(
                    case["id"],
                    case["kind"],
                    result["status"],
                    result.get("reason"),
                    "recall=",
                    recall,
                    "tools=",
                    result["calls"],
                    "ms=",
                    result["elapsed_ms"],
                    flush=True,
                )

        app.state.intern_index.close()
        app.state.engine.dispose()

    answer = [row for row in rows if row["expected"] == "answer"]
    refused = [row for row in rows if row["expected"] == "refuse"]
    summary = {
        "cases": len(rows),
        "answer_cases": len(answer),
        "recall_at_3_mean": (
            sum(row["recall_at_3"] for row in answer) / len(answer) if answer else None
        ),
        "fields_correct": sum(row["fields_correct"] is True for row in answer),
        "citations_correct": sum(row["citations_correct"] is True for row in answer),
        "evidence_read": sum(row["evidence_read"] is True for row in answer),
        "refused_correctly": sum(row["refused"] is True for row in refused),
        "unexpected_accepts": sum(row["refused"] is not True for row in refused),
    }
    result = {
        "as_of": "2026-12-18",
        "scope": "visible fictional smoke cases; one run; no sealed set",
        "runtime": {
            "model": "simulated OpenAI-compatible tools reply via httpx2.MockTransport",
            "embedding": "simulated qwen3.7-text-embedding responses via httpx2.MockTransport; 1024 dims",
            "structure": "model proposes from raw evidence; server independently verifies fields/quote/spans",
            "tool_execution": "actual LangGraph loop and server-side read-only tools",
            "real_model_requests": 0,
            "real_embedding_requests": 0,
        },
        "metrics": {
            "recall_at_3": "target chunks specified in cases.json, checked in top three only",
            "fields_correct": "kind/operator/value equal frozen expected seven for all valid cases",
            "citations_correct": "all seven source lookups return the exact quote/location",
            "evidence_read": "a successful read_policy_evidence tool result exists in this run",
            "refused": "unsupported or conflicting policy produces no answer",
            "tool_calls": "executed server-side tools; unknown/unstarted is null",
            "elapsed_ms": "sum of local SSE node elapsed values; null if no flow",
            "usage": "simulated tool-call response usage; null when unavailable",
            "embedding_usage": "simulated embedding response usage/requests; null when unavailable",
        },
        "summary": summary,
        "rows": rows,
    }
    (out / "comparison.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    target = (
        Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / ".local/v14-policy-agent-eval"
    )
    began = time.perf_counter()
    run(target)
    print(f"wrote {target / 'comparison.json'} in {time.perf_counter() - began:.1f}s")
