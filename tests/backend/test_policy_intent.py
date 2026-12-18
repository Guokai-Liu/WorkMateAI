"""Question support, dispatch and next-turn isolation against published fixtures."""

import json

import pytest
from test_document_api import SEEDS, UPGRADED
from test_knowledge import REF, RUN
from test_reliability import execute, snap, start
from test_retrieval import QUESTION, release

from workmate import evidence, retrieval
from workmate.db import transaction
from workmate.provider import MockProvider
from workmate.store import sql

PASSWORD = "公司电脑密码多久必须更换一次？"
DISPOSAL = "设备报废要交给谁？"
BORROWED = "借来的办公本能再申请一台吗？"
UNSUPPORTED = [
    PASSWORD,
    "电脑丢了向谁挂失？",
    "电脑丢失后赔偿标准是多少？",
    "公司电脑怎么换电池？",
    "公司内网网址是什么？",
    "Wi-Fi 密码多久换一次？",
    "电脑报销额度是多少？",
    "台式电脑可以原价买断吗？",
    "笔记本换新时怎么迁移文件？",
    "电脑更换屏幕的条件是什么？",
    "内网故障自查和换机条件分别是什么？",
    "电脑能换新吗，密码怎么重置？",
    "内网打不开怎么办，网址又是什么？",
    "办公电脑",
    "用了三年就能换吗？",
    "内网",
    "换机审批需要几个工作日？",
    "换机审批需要多久？",
    "换机",
    "内网故障的原因是什么？",
    "电脑换机要什么条件？顺便查一下年假。",
    "电脑怎么更换内存条？",
    "内网故障是由谁负责的？",
    "公司电脑换机后旧硬盘归谁？",
    "新员工访问办公网需要哪些权限？",
    "台式机能申请换机吗？",
    "Wi-Fi 新密码怎么设置？",
]
POLICIES = [
    DISPOSAL,
    "试用期最长几个月？",
    "员工婚假有几天？",
    "我们单位产假多少天？",
    "离职时资产要归还给哪个部门？",
    "陪产假如何申请？",
    "固定资产报损流程是什么？",
    "实习生转正标准是什么？",
]
SUPPORTED = [
    (QUESTION, 4),
    ("领用笔记本满３６个月，可以申请换新吗？", 4),
    ("更换办公电脑需要哪些条件？", 4),
    ("换机申请由谁审核？", 4),
    ("办公笔记本几年能换机？", 4),
    ("电脑能否换机？", 4),
    ("换机有什么例外？", 4),
    ("同一台电脑能重复申请换机吗？", 4),
    ("借用的笔记本能换吗？", 4),
    (BORROWED, 4),
    ("内网连不上，如何自查？", 3),
    ("网络故障时怎么自查？", 3),
    ("办公网无法访问怎么办？", 3),
    ("电脑无法访问内网，怎么排查？", 3),
    ("公司笔记本用满三年就能直接更换吗？", 4),
    ("办公本的换机年限是多少？", 4),
    ("申请更换笔记本电脑需满足哪些条件？", 4),
    ("Wi-Fi 连接异常，如何排查？", 3),
]


class Spy(MockProvider):
    def __init__(self):
        super().__init__(0)
        self.requests = []

    async def stream(self, req):
        self.requests.append(req.messages)
        async for part in super().stream(req):
            yield part


@pytest.mark.parametrize(
    "text,cards,hint",
    [
        *((q, 0, "chat") for q in UNSUPPORTED + POLICIES),
        *((q, n, None) for q, n in SUPPORTED),
        *(
            (q, 0, mode)
            for mode in (None, "knowledge", "legacy")
            for q in [PASSWORD, *POLICIES[:4]]
        ),
        *((BORROWED, 4, mode) for mode in ("chat", "knowledge", "legacy")),
        ("你好", 0, "knowledge"),
    ],
)
def test_policy_route(app, client, url, text, cards, hint):
    release(app)
    release(app, (SEEDS / "intranet.txt").read_bytes(), category="guide", filename="内网.txt")
    engine = app.state.engine
    selected = retrieval.retrieve(engine, "lin", text)
    body = {"text": text, "client_message_id": "fixture"}
    if hint not in (None, "legacy"):
        body["mode"] = hint
    receipt = client.post(url, json=body)
    assert receipt.status_code == 202
    rid = receipt.json()["run_id"]
    queued = snap(client, rid)["channel"]
    if hint == "legacy":
        with transaction(engine, True) as db:
            sql(db, "UPDATE agent_run SET channel='chat' WHERE id=?", rid)
    mock = Spy()
    execute(app, mock)
    calls = len(mock.requests)
    run = snap(client, rid)
    history = client.get(url)
    assert history.status_code == 200 and history.json() == client.get(url).json()
    reply = history.json()["items"][-1]
    refs = reply.get("citations", [])
    replay = client.get(RUN + rid + "/events")
    assert replay.status_code == 200
    with transaction(engine) as db:
        result = sql(
            db, "SELECT reason,claim_count FROM knowledge_result WHERE run_id=?", rid
        ).first()
        db_count = sql(db, "SELECT count(*) FROM citation").scalar()
        deltas = sql(db, "SELECT count(*) FROM run_event WHERE kind='message.delta'").scalar()
        assert sql(db, "SELECT count(*) FROM agent_run").scalar() == 1
        assert sql(db, "PRAGMA foreign_keys").scalar() == 1
        assert not sql(db, "PRAGMA foreign_key_check").all()
        assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
    start(client, url, "你好", "next")
    follow = execute(app, mock)
    print(
        "CASE",
        json.dumps(
            {
                "text": text,
                "mode": hint,
                "expected": cards,
                "selection": selected.reason,
                "ordinals": [h.ordinal for h in selected.hits],
                "queued": queued,
                "channel": run["channel"],
                "attempts": run["attempts"],
                "calls": calls,
                "reason": result[0] if result else None,
                "refs": len(refs),
                "db": db_count,
                "deltas": deltas,
                "next_roles": [r for r, _ in follow],
            },
            ensure_ascii=False,
        ),
    )
    assert run["status"] == "completed" and run["channel"] == queued == "knowledge"
    assert calls == run["attempts"] == deltas == 0
    assert follow == [("user", "你好")] and mock.requests == [follow]
    assert replay.text.count("event: run.completed") == 1 and "message.delta" not in replay.text
    assert "knowledge.checking" in replay.text and not run["partial_text"]
    assert len(refs) == db_count == cards
    if cards:
        assert selected.reason == "ok" and result == ("ok", cards)
        assert ("36 个日历月" if cards == 4 else "确认网线") in reply["text"]
        if cards == 4:
            assert "借用设备不适用" in reply["text"] and "IT 审核" in reply["text"]
        for ref in refs:
            opened = client.get(REF + ref["id"])
            assert opened.status_code == 200
            card = opened.json()
            assert card["text"][card["start"] : card["end"]] in reply["text"]
    else:
        assert selected.reason == "low_relevance" and not selected.hits
        assert result == ("low_relevance", 0)
        assert reply["text"] == evidence.REFUSALS["low_relevance"]


def test_personal_chat_and_recall_stay_free(app, client, url):
    mock = Spy()
    for i, text in enumerate(["你好", "我的电脑型号是 ThinkPad T14。", "我的电脑型号是什么？"]):
        rid = start(client, url, text, str(i))
        execute(app, mock)
        run = snap(client, rid)
        assert run["channel"] == "chat" and run["attempts"] == 1
    assert len(mock.requests) == 3
    assert mock.requests[-1][-3] == ("user", "我的电脑型号是 ThinkPad T14。")
    for q in ("我的电脑是什么型号？", "你还记得我的笔记本的型号吗？", "什么是神经网络？"):
        assert not retrieval.requires_evidence(q)


def test_different_active_term_and_password(app, client, url):
    release(app, UPGRADED)
    for i, text in enumerate([QUESTION, PASSWORD]):
        start(client, url, text, str(i))
        execute(app, Spy())
        reply = client.get(url).json()["items"][-1]
        assert len(reply["citations"]) == (4 if i == 0 else 0)
        assert ("48 个日历月" in reply["text"]) == (i == 0)
        assert "36 个日历月" not in reply["text"]


def test_wrong_candidate_set_cannot_authorize_unrelated_question(app, client, url, monkeypatch):
    release(app)
    valid = retrieval.retrieve(app.state.engine, "lin", QUESTION)
    assert valid.reason == "ok"
    # Even two matching stale retrieval responses must not authorize this purpose.
    monkeypatch.setattr(retrieval, "select", lambda *args, **kwargs: valid)
    rid = start(client, url, PASSWORD)
    execute(app, Spy())
    reply = client.get(url).json()["items"][-1]
    assert reply["text"] in evidence.REFUSALS.values() and not reply["citations"]
    assert snap(client, rid)["attempts"] == 0
