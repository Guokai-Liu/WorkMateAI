"""Replaceable tool-calling model boundary for V1.4, offline by default."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol

import httpx2
from openai import AsyncOpenAI

MODEL = "deepseek-v4.1-flash-1214"
BASE_URL = "https://ws-fictional.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
API_KEY = "offline-only-fictional"
LABEL = "模拟模型回包 · OpenAI 兼容 tools 协议 · 离线"


class ModelRefusal(ValueError):
    """The SDK returned an explicit refusal field instead of a usable reply."""


@dataclass(frozen=True)
class ModelReply:
    message: dict
    usage: dict | None
    finish_reason: str | None


class ToolModel(Protocol):
    label: str

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply: ...


def _usage(response) -> dict | None:
    value = getattr(response, "usage", None)
    if value is None:
        return None
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    numbers = [getattr(value, field, None) for field in fields]
    if any(type(number) is not int or number < 0 for number in numbers):
        return None
    return dict(zip(fields, numbers, strict=True))


class OpenAICompatibleToolModel:
    """The only network-shaped boundary; this round accepts a MockTransport only."""

    label = LABEL

    def __init__(self, transport: httpx2.AsyncBaseTransport) -> None:
        if type(transport) is not httpx2.MockTransport:
            raise ValueError("V1.4 offline only: an in-memory MockTransport is required")
        self.model = MODEL
        self.client = AsyncOpenAI(
            api_key=API_KEY,
            base_url=BASE_URL,
            max_retries=0,
            timeout=30,
            http_client=httpx2.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=30,
            ),
        )

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            max_tokens=2048,
            temperature=0,
        )
        if len(response.choices) != 1:
            raise ValueError("chat completion must contain one choice")
        if getattr(response, "model", None) != self.model:
            raise ValueError("chat completion model mismatch")
        message = response.choices[0].message
        refusal = getattr(message, "refusal", None)
        if refusal is not None and refusal != "":
            raise ModelRefusal("model_refused")
        content = message.content
        if content is not None and type(content) is not str:
            raise ValueError("only text content is accepted")
        calls = message.tool_calls or []
        wire: dict = {"role": "assistant", "content": content}
        if calls:
            wire["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in calls
            ]
        return ModelReply(wire, _usage(response), response.choices[0].finish_reason)

    async def close(self) -> None:
        await self.client.close()


def _combined_usage(body: dict) -> dict:
    """Values come from the simulated wire response, not a real model biller."""

    prompt = max(1, sum(len(str(item.get("content") or "")) for item in body["messages"]) // 4)
    completion = 24
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _response(body: dict, message: dict, finish: str) -> httpx2.Response:
    usage = _combined_usage(body)
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-intern-simulated",
            "object": "chat.completion",
            "created": 0,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish,
                }
            ],
            "usage": usage,
        },
    )


_SIM_CLAUSE_PATTERNS = (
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


def _squash(text: str) -> tuple[str, list[int]]:
    positions = [index for index, char in enumerate(text) if not char.isspace()]
    return "".join(text[index] for index in positions), positions


def _candidate_from_evidence(result: dict) -> dict | None:
    """Offline simulation only: an independent grammar parser over evidence.

    It intentionally does not call policy_rules.propose/extract/verify or
    _structured_facts. It is still a deterministic fixture that mirrors the
    same fictional grammar the server verifier knows, not a real model.
    """

    if result.get("status") != "ok" or type(result.get("text")) is not str:
        return None
    try:
        text = result["text"]
        squashed, positions = _squash(text)
        matches = {}
        for kind, pattern in _SIM_CLAUSE_PATTERNS:
            found = list(pattern.finditer(squashed))
            if len(found) != 1:
                return None
            matches[kind] = found[0]
        if int(matches["age"]["n"]) != int(matches["calendar"]["n"]):
            return None

        def value_of(kind: str, quote: str):
            if kind == "scope":
                asset = re.search(r"在用的(.+?)。", quote).group(1)
                return asset.removesuffix("电脑")
            if kind == "age":
                return int(matches[kind]["n"])
            if kind == "impact":
                return re.search(r"说明(.+?)\s*性能问题", quote).group(1).strip().removesuffix("的")
            if kind == "duplicate":
                return re.search(r"已有(.+?)\s*的换机申请时", quote).group(1).strip()
            if kind == "loan":
                return quote.removesuffix("不适用本条。").strip()
            if kind == "approval":
                return re.search(r"申请由\s*(.+?)\s*(?:审核|审批)", quote).group(1).strip()
            if kind == "calendar":
                return int(matches[kind]["n"])
            raise ValueError("unknown simulated fact")

        operator = {
            "scope": "requires",
            "age": ">=",
            "impact": "requires",
            "duplicate": "prohibits",
            "loan": "excludes",
            "approval": "review",
            "calendar": "anniversary",
        }
        facts = []
        for kind, match in matches.items():
            start = positions[match.start()]
            end = positions[match.end() - 1] + 1
            quote = text[start:end]
            value = value_of(kind, _squash(quote)[0])
            facts.append(
                {
                    "kind": kind,
                    "operator": operator[kind],
                    "value": value,
                    "unit": "日历月" if kind in ("age", "calendar") else "",
                    "version": result["version_id"],
                    "start": start,
                    "end": end,
                    "quote": quote,
                }
            )
        return {"facts": facts}
    except AttributeError, KeyError, TypeError, ValueError:
        return None


def _previous_call_names(messages: list[dict]) -> dict[str, str]:
    names = {}
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls", []):
                names[call["id"]] = call["function"]["name"]
    for message in messages:
        if message.get("role") == "tool" and message.get("tool_call_id") not in names:
            raise ValueError("tool message without matching assistant tool_call")
    return names


def simulated_transport() -> httpx2.MockTransport:
    """Deterministic offline model: search -> raw evidence -> proposed candidate.

    It reads only protocol messages and derives a candidate from the raw
    evidence tool result; no application tool supplies a precomputed answer.
    Tests replace this transport with other valid/illegal scripts.
    """

    def reply(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        messages = body["messages"]
        tools = {item["function"]["name"] for item in body.get("tools", [])}
        if not {"hybrid_search", "read_policy_evidence"} <= tools:
            raise ValueError("missing V1.4 tools")
        names = _previous_call_names(messages)
        last = messages[-1]
        if last["role"] == "user":
            question = last["content"]
            call = {
                "id": "call_search_1",
                "type": "function",
                "function": {
                    "name": "hybrid_search",
                    "arguments": json.dumps({"query": question}, ensure_ascii=False),
                },
            }
            return _response(
                body, {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
            )

        if last["role"] != "tool":
            raise ValueError("unexpected message sequence")
        name = names[last["tool_call_id"]]
        result = json.loads(last["content"])
        if name == "hybrid_search":
            if result.get("status") != "ok" or not result.get("candidates"):
                message = {"role": "assistant", "content": '{"refusal":"no_evidence"}'}
                return _response(body, message, "stop")
            call = {
                "id": "call_evidence_1",
                "type": "function",
                "function": {
                    "name": "read_policy_evidence",
                    "arguments": json.dumps(
                        {"version_id": result["version_id"], "generation": result["generation"]},
                        ensure_ascii=False,
                    ),
                },
            }
            return _response(
                body, {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
            )
        if name == "read_policy_evidence":
            candidate = _candidate_from_evidence(result)
            if candidate is not None:
                return _response(
                    body,
                    {"role": "assistant", "content": json.dumps(candidate, ensure_ascii=False)},
                    "stop",
                )
        return _response(body, {"role": "assistant", "content": '{"refusal":"invalid"}'}, "stop")

    return httpx2.MockTransport(reply)
