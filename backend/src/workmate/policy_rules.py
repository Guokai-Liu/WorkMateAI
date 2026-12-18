"""Narrow fictional policy dialect. The verifier never trusts model interpretations."""

import json
import re
from bisect import bisect_left
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from .store import digest


@dataclass(frozen=True)
class Block:
    kind: str
    level: int
    start: int
    end: int
    text: str
    location: dict[str, int | str]


@dataclass(frozen=True)
class Source:
    version: str
    revision: int
    generation: int
    sha: str
    manifest: str
    text: str
    spans: tuple[tuple[int, int], ...]
    format: Literal["md", "txt", "pdf", "docx"] = "md"
    blocks: tuple[Block, ...] = ()


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Input(Strict):
    phrase: str = Field(min_length=1, max_length=32)


@tool(args_schema=Input)
def normalize_asset(phrase: str) -> str:
    """规范化企业笔记本名称。"""
    if phrase not in ("办公笔记本电脑", "办公笔记本"):
        raise ValueError
    return "办公笔记本"


@tool(args_schema=Input)
def calendar_months(phrase: str) -> str:
    """解析最低日历月数，不将日历月换算为天数。"""
    match = re.fullmatch(r"(?:满|达到)\s*([1-9][0-9]{0,2})\s*个日历月", phrase)
    if not match:
        raise ValueError
    return str(int(match[1]))


TOOLS = {t.name: t for t in (normalize_asset, calendar_months)}


def propose(text: str) -> AIMessage:
    """Offline proposal only. The actual tool executor validates the entire batch."""
    calls = []
    for name, pattern in (
        ("normalize_asset", r"办公笔记本(?:电脑)?"),
        ("calendar_months", r"(?:满|达到)\s*[0-9]+\s*个日历月"),
    ):
        match = re.search(pattern, text)
        if match:
            calls.append({"name": name, "args": {"phrase": match[0]}, "id": f"call-{len(calls)}"})
    return AIMessage(content="", tool_calls=calls)


def approved(message: AIMessage, text: str) -> list[dict]:
    calls = message.tool_calls
    if (
        message.content
        or message.invalid_tool_calls
        or message.additional_kwargs
        or len(calls) != len(TOOLS)
        or {c["name"] for c in calls} != set(TOOLS)
        or len({c["id"] for c in calls}) != len(calls)
    ):
        raise ValueError
    for call in calls:
        if (
            set(call) != {"name", "args", "id", "type"}
            or call["type"] != "tool_call"
            or not re.fullmatch(r"[\w-]{1,48}", call["id"] or "", re.ASCII)
            or Input.model_validate(call["args"]).phrase not in text
        ):
            raise ValueError
    return calls


class Fact(Strict):
    kind: Literal["scope", "age", "impact", "duplicate", "loan", "approval", "calendar"]
    operator: Literal["requires", ">=", "excludes", "prohibits", "review", "anniversary"]
    value: int | str
    unit: Literal["日历月", ""]
    version: str
    start: int
    end: int
    quote: str


class Draft(Strict):
    facts: list[Fact] = Field(min_length=7, max_length=7)


_TITLE = "终端设备管理办法（虚构示例）"
_DISCLAIMER = "以下条款仅用于企知助手离线演示，不代表任何真实单位的制度。"
_SECTIONS = ("第一条 适用范围", "第二条 换机条件与例外", "第三条 年限计算")
_TABLE_HEADERS = frozenset(("条件", "原文", "条款", "内容", "要求", "项目", "类别", "序号", "依据"))
_ROW_LABELS = {
    "scope": ("适用范围", "范围", "适用对象"),
    "age": ("申请条件", "最低年限", "年限"),
    "impact": ("性能说明", "性能问题", "说明"),
    "duplicate": ("重复申请", "申请限制", "限制", "例外"),
    "loan": ("借用设备", "借用例外", "借用", "例外"),
    "approval": ("审批与交付", "审批", "交付", "审批流程"),
    "calendar": ("满期日", "年限计算", "计算", "期满日"),
}


def _squash(text: str) -> tuple[str, list[int]]:
    positions = [i for i, char in enumerate(text) if not char.isspace()]
    return "".join(text[i] for i in positions), positions


def _label(text: str) -> str:
    return text.rstrip("：:").strip()


_HEADERS_S = frozenset(_squash(_label(item))[0] for item in _TABLE_HEADERS)
_ROW_LABELS_S = {
    kind: frozenset(_squash(_label(item))[0] for item in labels)
    for kind, labels in _ROW_LABELS.items()
}
_STRUCTURAL_S = tuple(_squash(item)[0] for item in (_TITLE, _DISCLAIMER, *_SECTIONS))
_CLAUSE_PATTERNS = (
    ("scope", re.compile(r"本办法适用于员工本人领用并在用的办公笔记本(?:电脑)?。")),
    (
        "age",
        re.compile(
            r"申请条件：从领用日起(?:满|达到)(?P<n>[1-9][0-9]{0,2})个日历月"
            r"（(?P<y>[一二三四五六七八九十])年），且设备仍由本人在用。"
        ),
    ),
    ("impact", re.compile(r"申请人(?:须|必须|应当)说明影响工作的性能问题。")),
    (
        "duplicate",
        re.compile(r"例外：同一设备已有待审批或已批准的换机申请时，(?:不得|禁止)重复申请。"),
    ),
    ("loan", re.compile(r"借用设备不适用本条。")),
    (
        "approval",
        re.compile(
            r"满(?P<y>[一二三四五六七八九十])年不等于自动获批。"
            r"申请由IT(?:审核|审批)，审批通过后另行安排交付。"
        ),
    ),
    (
        "calendar",
        re.compile(
            r"领用日加(?P<n>[1-9][0-9]{0,2})个日历月为满期日。"
            r"目标月份没有对应日期时取该月最后一天。"
        ),
    ),
)


def _mark(covered: bytearray, text: str, needle: str) -> None:
    cursor = 0
    while True:
        found = text.find(needle, cursor)
        if found < 0:
            return
        covered[found : found + len(needle)] = b"\x01" * len(needle)
        cursor = found + 1


def _block_ranges(source: Source, positions: list[int]) -> list[tuple[Block, int, int]]:
    rows: list[tuple[Block, int, int]] = []
    for block in source.blocks:
        start = bisect_left(positions, block.start)
        end = bisect_left(positions, block.end)
        if end <= start:
            continue
        if source.text[block.start : block.end] != block.text:
            raise ValueError
        rows.append((block, start, end))
    return rows


def _locate(source: Source, start: int, end: int) -> dict[str, int | str] | None:
    if source.format == "pdf":
        blocks = [b for b in source.blocks if b.start < end and start < b.end]
        if not blocks or any(
            b.location.get("format") != "pdf" or "page" not in b.location for b in blocks
        ):
            return None
        pages = sorted({int(block.location["page"]) for block in blocks})
        location: dict[str, int | str] = {"format": "pdf", "page": pages[0]}
        if pages[-1] != pages[0]:
            location["page_end"] = pages[-1]
        return location
    if source.format == "docx":
        containing = [b for b in source.blocks if b.start <= start and end <= b.end]
        if len(containing) != 1:
            return None
        return dict(containing[0].location)
    return None


def _structured_facts(source: Source) -> list[dict]:
    if source.format not in ("pdf", "docx") or not source.blocks:
        raise ValueError
    text = source.text
    squashed, positions = _squash(text)
    if not squashed:
        raise ValueError

    matches = {}
    covered_clause = bytearray(len(squashed))
    for kind, pattern in _CLAUSE_PATTERNS:
        found = list(pattern.finditer(squashed))
        if len(found) != 1:
            raise ValueError
        match = found[0]
        if any(
            match.start() < other["match"].end() and other["match"].start() < match.end()
            for other in matches.values()
        ):
            raise ValueError
        matches[kind] = {"match": match}
        covered_clause[match.start() : match.end()] = b"\x01" * (match.end() - match.start())

    age = matches["age"]["match"]
    approval = matches["approval"]["match"]
    calendar = matches["calendar"]["match"]
    months = int(age["n"])
    years = age["y"]
    if (
        months != 12 * ("一二三四五六七八九十".index(years) + 1)
        or approval["y"] != years
        or int(calendar["n"]) != months
    ):
        raise ValueError

    covered_struct = bytearray(len(squashed))
    for needle in _STRUCTURAL_S:
        _mark(covered_struct, squashed, needle)

    ranges = _block_ranges(source, positions)
    if not ranges:
        raise ValueError
    by_row: dict[tuple[int, int], list[tuple[Block, int, int]]] = {}
    table_keys: set[tuple[int, int]] = set()
    for block, start, end in ranges:
        if "table" in block.location:
            key = (int(block.location["table"]), int(block.location["row"]))
            table_keys.add(key)
            by_row.setdefault(key, []).append((block, start, end))
        elif not all(covered_clause[i] or covered_struct[i] for i in range(start, end)):
            raise ValueError

    for key in table_keys:
        items = by_row[key]
        kinds = set()
        for block, start, end in items:
            if not source.text[block.start : block.end]:
                raise ValueError
            for kind, entry in matches.items():
                match = entry["match"]
                if match.start() < end and start < match.end():
                    kinds.add(kind)
        for block, start, end in items:
            if all(covered_clause[i] or covered_struct[i] for i in range(start, end)):
                continue
            if any(covered_clause[i] for i in range(start, end)):
                raise ValueError
            label = _squash(_label(squashed[start:end]))[0]
            if not kinds:
                if label not in _HEADERS_S:
                    raise ValueError
            else:
                allowed: set[str] = set()
                for kind in kinds:
                    allowed.update(_ROW_LABELS_S[kind])
                if label not in allowed:
                    raise ValueError

    specs = (
        ("scope", "requires", "办公笔记本", ""),
        ("age", ">=", months, "日历月"),
        ("impact", "requires", "影响工作", ""),
        ("duplicate", "prohibits", "待审批或已批准", ""),
        ("loan", "excludes", "借用设备", ""),
        ("approval", "review", "IT", ""),
        ("calendar", "anniversary", months, "日历月"),
    )
    facts = []
    for kind, operator, value, unit in specs:
        match = matches[kind]["match"]
        start = positions[match.start()]
        end = positions[match.end() - 1] + 1
        if source.format == "docx":
            containing = [
                block for block in source.blocks if block.start <= start and end <= block.end
            ]
            if len(containing) != 1:
                raise ValueError
            location = dict(containing[0].location)
        else:
            location = _locate(source, start, end)
            if location is None:
                raise ValueError
        ordinal = next(
            (
                index
                for index, (left, right) in enumerate(source.spans, 1)
                if left <= start and end <= right
            ),
            None,
        )
        if ordinal is None:
            raise ValueError
        quote = text[start:end]
        if not quote or source.text[start:end] != quote:
            raise ValueError
        facts.append(
            {
                "kind": kind,
                "operator": operator,
                "value": value,
                "unit": unit,
                "version": source.version,
                "start": start,
                "end": end,
                "quote": quote,
                "ordinal": ordinal,
                "sha": digest(quote),
                "location": location,
            }
        )
    return facts


def extract(
    source: Source, message: AIMessage, replies: list[ToolMessage], fault: bool
) -> AIMessage:
    """Produce a structured draft from observed sentences and matched tool replies."""
    calls = approved(message, source.text)
    values = {}
    for call, reply in zip(calls, replies, strict=True):
        if (
            not isinstance(reply, ToolMessage)
            or reply.tool_call_id != call["id"]
            or reply.status != "success"
            or reply.name != call["name"]
            or type(reply.content) is not str
        ):
            raise ValueError
        values[reply.name] = reply.content
    months = int(values["calendar_months"])
    if source.format in ("pdf", "docx"):
        data = []
        for expected in _structured_facts(source):
            data.append(
                {
                    "kind": expected["kind"],
                    "operator": expected["operator"],
                    "value": (
                        values["normalize_asset"]
                        if expected["kind"] == "scope"
                        else months
                        if expected["kind"] in ("age", "calendar")
                        else expected["value"]
                    ),
                    "unit": expected["unit"],
                    "version": expected["version"],
                    "start": expected["start"],
                    "end": expected["end"],
                    "quote": expected["quote"],
                }
            )
        if fault and data:
            data[0]["end"] += 1
        return AIMessage(content=json.dumps({"facts": data}, ensure_ascii=False))
    data = []
    for m in re.finditer(r"[^。\n]+。", source.text):
        sentence = m[0]
        if "适用于员工" in sentence:
            fact = ("scope", "requires", values["normalize_asset"])
        elif "申请条件" in sentence:
            fact = ("age", ">=", months)
        elif "性能问题" in sentence:
            fact = ("impact", "requires", "影响工作")
        elif "重复申请" in sentence:
            fact = ("duplicate", "prohibits", "待审批或已批准")
        elif "借用设备" in sentence:
            fact = ("loan", "excludes", "借用设备")
        elif "自动获批" in sentence:
            end = source.text.index("。", m.end()) + 1
            sentence = source.text[m.start() : end]
            fact = ("approval", "review", "IT")
        elif "满期日" in sentence:
            sentence = source.text[m.start() :].rstrip()
            fact = ("calendar", "anniversary", months)
        else:
            continue
        kind, op, value = fact
        data.append(
            {
                "kind": kind,
                "operator": op,
                "value": value,
                "unit": "日历月" if type(value) is int else "",
                "version": source.version,
                "start": m.start(),
                "end": m.start() + len(sentence),
                "quote": sentence,
            }
        )
    if fault and data:
        data[0]["end"] += 1
    return AIMessage(content=json.dumps({"facts": data}, ensure_ascii=False))


# Every character must be accounted for, including exceptions outside the main clause.
DOCUMENT = re.compile(
    r"# 终端设备管理办法（虚构示例）\n\n以下条款仅用于企知助手离线演示，不代表任何真实单位的制度。\n\n"
    r"## 第一条 适用范围\n\n(?P<scope>本办法适用于员工本人领用并在用的办公笔记本(?:电脑)?。)\n\n"
    r"## 第二条 换机条件与例外\n\n"
    r"(?P<age>申请条件：从领用日起(?:满|达到) *(?P<n>[1-9][0-9]{0,2}) *个日历月"
    r"（(?P<years>[一二三四五六七八九十])年），且设备仍由本人在用。)"
    r"(?P<impact>申请人(?:须|必须|应当)说明影响工作的性能问题。)\n\n"
    r"(?P<duplicate>例外：同一设备已有待审批或已批准的换机申请时，(?:不得|禁止)重复申请。)"
    r"(?P<loan>借用设备不适用本条。)\n\n"
    r"(?P<approval>满(?P=years)年不等于自动获批。申请由 IT (?:审核|审批)，审批通过后另行安排交付。)\n\n"
    r"## 第三条 年限计算\n\n"
    r"(?P<calendar>领用日加 *(?P=n) *个日历月为满期日。目标月份没有对应日期时取该月最后一天。)\n?"
)


def verify(source: Source, candidate: AIMessage) -> list[dict]:
    if (
        candidate.tool_calls
        or candidate.invalid_tool_calls
        or candidate.additional_kwargs
        or type(candidate.content) is not str
        or len(candidate.content) > 8192
    ):
        raise ValueError

    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        return values

    draft = Draft.model_validate(json.loads(candidate.content, object_pairs_hook=unique))
    if source.format in ("pdf", "docx"):
        expected = _structured_facts(source)
        fields = ("kind", "operator", "value", "unit", "version", "start", "end", "quote")
        results = []
        for fact, item in zip(draft.facts, expected, strict=True):
            if any(getattr(fact, field) != item[field] for field in fields):
                raise ValueError
            results.append(
                dict(
                    **fact.model_dump(),
                    ordinal=item["ordinal"],
                    sha=digest(fact.quote),
                    location=item["location"],
                )
            )
        return results
    m = DOCUMENT.fullmatch(source.text)
    if not m or int(m["n"]) != 12 * ("一二三四五六七八九十".index(m["years"]) + 1):
        raise ValueError
    months = int(m["n"])
    rules = [
        ("scope", "requires", "办公笔记本", 2),
        ("age", ">=", months, 3),
        ("impact", "requires", "影响工作", 3),
        ("duplicate", "prohibits", "待审批或已批准", 3),
        ("loan", "excludes", "借用设备", 3),
        ("approval", "review", "IT", 3),
        ("calendar", "anniversary", months, 4),
    ]
    results = []
    for fact, (kind, op, value, ordinal) in zip(draft.facts, rules, strict=True):
        start, end = m.span(kind)
        left, right = source.spans[ordinal - 1]
        if (
            not left <= start < end <= right
            or (fact.start, fact.end) != (start, end)
            or fact.version != source.version
            or fact.kind != kind
            or fact.operator != op
            or fact.value != value
            or fact.unit != ("日历月" if type(value) is int else "")
            or fact.quote != source.text[start:end]
        ):
            raise ValueError
        results.append(dict(**fact.model_dump(), ordinal=ordinal, sha=digest(fact.quote)))
    return results
