"""Closed read capabilities. Identity is supplied by the runner, never by the planner."""

import calendar
import re
from datetime import date
from zoneinfo import ZoneInfo

from sqlalchemy import Connection

from . import business, devices, evidence, retrieval, ticket_tools
from .store import Problem, row

MODEL = "mock-assist-v1"
SERVICE = "get_service_status"
POLICY = "search_policy"
DEVICE = devices.TOOL
LIST = "list_my_applications"
GET = "get_application"
CHECK = "check_replacement"
STOCK = "check_stock"
LABELS = {
    DEVICE: "本人设备",
    SERVICE: "内网状态",
    POLICY: "核对制度原文",
    LIST: "本人申请",
    GET: "申请详情",
    CHECK: "核对换机条件",
    STOCK: "本区可供情况",
    "get_ticket": "工单详情",
    "list_my_tickets": "本人工单",
}
STATUS = {"pending": "待审批", "approved": "已批准", "rejected": "已拒绝"}
# Offline configuration for the two known, issued (not borrowed) notebooks.
ISSUED = {
    ("lin", "D-1004", "2022-01-31"),
    ("lin", "D-1005", "2021-03-31"),
    ("lin", "D-1001", "2023-05-08"),
    ("chen", "D-2001", "2025-09-16"),
}
SKUS = {"north": "NB-N-14", "south": "NB-S-16"}
SOURCES = {
    "device": (
        "换机条件是什么？",
        "184ef7e1796ce1ad1021474ce9952e1f46df62150fc37ea51c9e8257d58638c2",
    ),
    "network": ("内网故障自查", "c59a737cf342afae74fefa66cf4f486d6d5ad284b492916c4767cb4069bf338e"),
}
RULES = {SOURCES["device"][1]: 36}


def intent(text: str) -> dict | None:
    q = re.sub(ticket_tools.PREFIX, "", text, count=1).rstrip("？?。")
    if m := re.fullmatch(
        r"(?:我的?)?(?:换机)?(?:申请(?:号|编号)?)?\s*(AP-[NS]-[0-9]{2})\s*(?:的)?(?:详情|审批结果|状态|进度|怎么样了|是什么状态)?",
        q,
    ):
        return {"kind": "detail", "number": m[1]}
    if m := re.fullmatch(
        r"(?:我的?|本人|我名下的?)(?:有哪些|有)?(待审批|已批准|已拒绝)?的?(?:换机)?申请(?:有哪些|列表|状态|进度|审批结果|详情)?",
        q,
    ):
        return {
            "kind": "apps",
            "status": next((k for k, v in STATUS.items() if v == m[1]), None),
            "choose": q.endswith(("详情", "审批结果", "进度")),
        }
    if q in ("内网状态", "内网正常吗", "内网有公共故障吗", "内网服务状态"):
        return {"kind": "service"}
    if m := re.fullmatch(
        r"(仅我|只有我|多人|大家|我)?(?:的)?(?:内网|网络)(断|连不上|不通|无法访问|访问不了|连接失败|打不开|很慢|故障|有问题|异常)?(?:了|怎么办)?",
        q,
    ):
        return {
            "kind": "network",
            "symptom": m[2] if m[2] not in ("故障", "异常", "有问题") else None,
            "scope": "group"
            if m[1] in ("多人", "大家")
            else "solo"
            if m[1] in ("仅我", "只有我")
            else None,
        }
    if q in ("换机条件是什么", "换机条件", "换机制度", "换机有什么条件", "内网故障自查"):
        return {"kind": "policy", "topic": "network" if q.startswith("内网") else "device"}
    if q in (
        "标准电脑有库存吗",
        "电脑有库存吗",
        "换机有库存吗",
        "标准笔记本有货吗",
        "库存可供情况",
    ):
        return {"kind": "stock"}
    if m := re.fullmatch(
        r"(?:我的?|本人)?(?:电脑|笔记本|设备)?\s*(D-[0-9]{4})?\s*(?:能否|能|可以|符合|是否符合|是否可以)(?:申请)?(?:换机|更换|换电脑|更换电脑|换)(?:条件)?吗?",
        q,
    ):
        return {"kind": "replacement", "asset": m[1]}
    return None


def policy(db: Connection, owner: str, topic: str) -> dict:
    question, pin = SOURCES[topic]
    allowed = retrieval.allowed(db, owner)
    sel = retrieval.select(db, allowed, question)
    if sel.reason != "ok" or not sel.hits:
        return {"valid": False}
    hit = sel.hits[0]
    if not any(s["id"] == hit.vid and s["raw_sha256"] == pin for s in allowed):
        return {"valid": False}
    code, text = evidence.verify(sel, evidence.propose(sel), question=question)
    if code != "ok":
        return {"valid": False}
    return {
        "valid": True,
        "expires_at": row(db, "SELECT effective_to FROM document_version WHERE id=?", hit.vid)[
            "effective_to"
        ],
        "ref": hit.vid,
        "generation": hit.generation,
        "chunks": [h.ordinal for h, _ in evidence.sections(sel)],
        "text": text,
        "sha": pin,
    }


def anniversary(issued: str, months: int) -> date:
    start = date.fromisoformat(issued)
    y, m = divmod(start.year * 12 + start.month - 1 + months, 12)
    return date(y, m + 1, min(start.day, calendar.monthrange(y, m + 1)[1]))


def replacement(db: Connection, owner: str, asset: str, exclude: str | None = None) -> dict:
    item = next((d for d in devices.list_my_devices(db, owner) if d["asset_no"] == asset), None)
    if not item:
        raise Problem(404, "NOT_FOUND")
    proof = policy(db, owner, "device")
    months = RULES.get(proof.get("sha"))
    if (
        not months
        or (owner, asset, item["issued_on"]) not in ISSUED
        or item["category"] != "笔记本"
    ):
        return {"reason_codes": ["unknown"]}
    limit = anniversary(item["issued_on"], months)
    codes = []
    if row(
        db,
        "SELECT 1 FROM application WHERE device_id=? AND status IN ('pending','approved') AND number IS NOT ?",
        asset,
        exclude,
    ):
        codes.append("duplicate")
    if business.now().astimezone(ZoneInfo("Asia/Shanghai")).date() < limit:
        codes.append("early")
    return {
        "reason_codes": codes or ["needs_reason"],
        "policy_ref": proof["ref"],
        "due": str(limit),
    }


def accepts(name: str, args: dict) -> bool:
    """Closed schemas for the multi-step dispatcher, in addition to per-turn allow lists."""
    if type(args) is not dict or any(
        type(k) is not str or type(v) is not str for k, v in args.items()
    ):
        return False
    match name:
        case "list_my_devices":
            return not args
        case "get_service_status":
            return args == {"service": "intranet"}
        case "list_my_applications":
            return not args or (args.keys() == {"status"} and args["status"] in STATUS)
        case "get_application":
            return args.keys() == {"number"} and bool(
                re.fullmatch(r"AP-[NS]-[0-9]{2}", args["number"])
            )
        case "check_replacement":
            return args.keys() == {"asset"} and bool(re.fullmatch(r"D-[0-9]{4}", args["asset"]))
        case "check_stock":
            return args == {"sku": "regional_standard"}
        case "search_policy":
            return any(
                args == {"query": spec[0], "category": topic} for topic, spec in SOURCES.items()
            )
        case _:
            return False


def read(db: Connection, owner: str, name: str, args: dict) -> dict | list:
    if not accepts(name, args):
        raise Problem(403, "UNKNOWN_TOOL")
    devices.employee(db, owner)
    user = {"user_ref": owner, "role": "employee"}
    if name == DEVICE:
        return devices.list_my_devices(db, owner)
    if name == SERVICE:
        data = row(db, "SELECT * FROM service_snapshot WHERE service='intranet'")
        from .mcp_service import query

        return query(dict(data) if data else None)
    if name == POLICY:
        return policy(db, owner, args["category"])
    if name == CHECK:
        return replacement(db, owner, args["asset"])
    if name == STOCK:
        scope = business.profile(db, user)["scope"]
        sku = SKUS[scope]
        item = business.one(
            db,
            "SELECT on_hand>reserved AS available,version FROM inventory WHERE scope=? AND sku=?",
            scope,
            sku,
        )
        return {"available": bool(item["available"]), "version": item["version"], "sku": sku}
    if name in (GET, LIST):
        if name == GET:
            items = [business.application(db, user, args["number"])]
        else:
            page = business.applications(db, user, args.get("status"), None, 20)
            if page["next_cursor"]:
                raise Problem(409, "TOO_MANY")
            items = page["items"]
        if any(
            not re.fullmatch(r"AP-[NS]-[0-9]{2}", i["number"]) or i["status"] not in STATUS
            for i in items
        ):
            raise Problem(409, "INVALID")
        return [{k: i[k] for k in ("number", "status", "version")} for i in items]
    raise Problem(403, "UNKNOWN_TOOL")


def tool(name: str, **arguments: str) -> dict:
    return {"kind": "tool_call", "name": name, "arguments": arguments}


def end(code: str, wait: bool = False) -> dict:
    return {"kind": "ask" if wait else "final", "code": code}


def candidates(state: dict, facts: dict) -> list[dict]:
    """Legal next actions. Never infer a selection from the order of multiple objects."""
    kind = state["kind"]
    if kind == "detail" or state.get("number"):
        return [end("detail") if GET in facts else tool(GET, number=state["number"])]
    if kind == "apps":
        if LIST not in facts:
            return [tool(LIST, **({"status": state["status"]} if state["status"] else {}))]
        return [
            end(
                "pick_app" if state["choose"] and facts[LIST] else "apps",
                bool(state["choose"] and facts[LIST]),
            )
        ]
    if kind == "stock":
        return [end("stock") if STOCK in facts else tool(STOCK, sku="regional_standard")]
    topic = state.get("topic", "device" if kind == "replacement" else "network")
    search = tool(POLICY, category=topic, query=SOURCES[topic][0])
    if kind == "policy":
        return [end("policy") if POLICY in facts else search]
    if kind in ("network", "service"):
        if SERVICE not in facts:
            return [tool(SERVICE, service="intranet")]
        status = facts[SERVICE]["status"]
        if status == "unknown" or kind == "service":
            return [end("service")]
        if state.get("feedback"):
            return [end("feedback")]
        if status == "outage" and not state.get("independent"):
            return [end("outage", True)]
        if not state["scope"] or not state["symptom"]:
            return [end("scope", True)]
        if state["scope"] == "group":
            return [end("group")]
    if DEVICE not in facts:
        options = [tool(DEVICE)]
        if kind == "replacement" and POLICY not in facts:
            options.append(search)
        return options
    if not facts[DEVICE]:
        return [end("empty")]
    if not state.get("asset") and len(facts[DEVICE]) > 1:
        return [end("pick_device", True)]
    asset = state.get("asset") or facts[DEVICE][0]["asset_no"]
    if not any(d["asset_no"] == asset for d in facts[DEVICE]):
        raise Problem(404, "NOT_FOUND")
    if POLICY not in facts:
        return [search]
    if not facts[POLICY]["valid"]:
        return [end("policy")]
    if kind == "network":
        return [end("advice", True)]
    if CHECK not in facts:
        return [tool(CHECK, asset=asset)]
    return [end("check")]


def options(code: str, facts: dict) -> dict:
    if code == "pick_device":
        return {v["asset_no"]: {"asset": v["asset_no"]} for v in facts[DEVICE]}
    if code == "pick_app":
        return {v["number"]: {"number": v["number"]} for v in facts[LIST]}
    if code == "scope":
        return {
            who + " · " + sym: {"scope": scope, "symptom": sym}
            for who, scope in [("仅我", "solo"), ("多人", "group")]
            for sym in ("无法访问", "很慢")
        }
    if code == "outage":
        return {
            "已恢复": {"feedback": "ok"},
            "仅我仍无法访问": {"scope": "solo", "symptom": "无法访问", "independent": True},
        }
    if code == "advice":
        return {"已恢复": {"feedback": "ok"}, "仍未解决": {"feedback": "unresolved"}}
    return {}


def render(code: str, state: dict, f: dict) -> str:
    if code in ("apps", "pick_app", "detail"):
        items = f[GET if code == "detail" else LIST]
        lines = [f"{i['number']} · {STATUS[i['status']]}（版本 {i['version']}）" for i in items]
        return "\n\n".join(lines or ["你目前没有符合条件的申请。"]) + (
            " 请选择申请号。" if code == "pick_app" else ""
        )
    if code == "stock":
        return (
            "本区标准电脑"
            + ("有可供库存" if f[STOCK]["available"] else "暂无可供库存")
            + "，仅供参考，未预留。"
        )
    if code in ("service", "outage"):
        data = f[SERVICE]
        if data["status"] == "unknown":
            return "内网状态未知，快照缺失、过期或未确认。请联系 IT 核实，稍后重新查询。"
        notice = (
            "内网有公共故障，影响内网接入，请关注公告，避免重复报障。"
            if data["status"] == "outage"
            else "快照显示内网服务正常，不能排除个人问题。"
        )
        return notice + " 更新于 " + data["observed_at"] + "。"
    if code == "group":
        return "多人受影响，快照尚未证实公共故障。请联系 IT 核对影响范围和首次出现时间。"
    if code == "scope":
        return "是哪种现象？请确认同区域同事是否也受影响。"
    if code == "empty":
        return "没有可核验的本人在用设备，请联系 IT。"
    if code == "pick_device":
        return "请选择涉及的本人设备：" + "、".join(
            d["asset_no"] + " " + d["category"] for d in f[DEVICE]
        )
    if code == "feedback":
        if state["feedback"] == "ok":
            return "已记录本次反馈：已恢复，排查结束。"
        return f"报障草稿（未提交）：仅本人内网{state['symptom']}，设备 {state.get('asset') or f[DEVICE][0]['asset_no']}。自查建议为核对网线或办公 Wi-Fi；反馈仍未解决。请向 IT 说明实际尝试和错误提示，勿提供密码。"
    p = f[POLICY]
    if not p["valid"]:
        return "缺少可核验的有效制度或指引，无法判断。请联系 IT。"
    source = (
        f"\n\n依据：{'内网故障自查' if p['sha'] == SOURCES['network'][1] else '终端设备管理办法'} · 版本 {p['ref'][:8]} · 片段 "
        + "、".join(map(str, p["chunks"]))
    )
    if code == "check":
        result = f[CHECK]
        if "unknown" in result["reason_codes"]:
            return "设备类型、领用性质或规则未确认，无法判断换机资格。" + source
        reasons = {
            "duplicate": "已有待审批或已批准申请，不得重复申请。",
            "early": "尚未满期。",
            "needs_reason": "仍须说明影响工作的性能问题，不能自动获批。",
        }
        return (
            f"满期日 {result['due']}。"
            + "".join(reasons[c] for c in result["reason_codes"])
            + source
        )
    return p["text"] + source + ("\n\n自查后是否恢复？" if code == "advice" else "")
