"""Provider contract. Input budget is a conservative UTF-8 byte estimate."""

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Protocol

SYSTEM_PROMPT = "你是企知助手。仅处理演示对话，不声称已访问企业系统或执行操作。"
INPUT_BYTES = 24000
OUTPUT_TOKENS = 2048
OVERHEAD = 32
SYSTEM_BYTES = len(SYSTEM_PROMPT.encode()) + OVERHEAD


@dataclass
class AttemptState:
    """Provider observations that survive a cancelled or failed stream read."""

    failure: Failure | None = None
    retry_blocked: bool = False


@dataclass(frozen=True)
class Request:
    messages: list[tuple[str, str]]
    model_alias: str
    cancel: asyncio.Event
    input_budget: int = INPUT_BYTES
    output_budget: int = OUTPUT_TOKENS
    timeout: float = 30
    total_timeout: float = 60
    attempt_state: AttemptState | None = None

    def bounded(self) -> Request:
        if not (0 < self.input_budget <= INPUT_BYTES and 0 < self.output_budget <= OUTPUT_TOKENS):
            raise Failure("configuration")
        if len(self.messages) % 2 != 1 or any(
            role != ("assistant" if i % 2 else "user") for i, (role, _) in enumerate(self.messages)
        ):
            raise Failure("protocol")
        pairs = [
            (self.messages[i][1], self.messages[i + 1][1])
            for i in range(len(self.messages) - 3, -1, -2)
        ]
        return replace(self, messages=context(pairs, self.messages[-1][1], self.input_budget))


@dataclass(frozen=True)
class Part:
    text: str = ""
    finish: str | None = None
    usage: dict | None = None
    # Evidence of generation can arrive without any public text.
    generated: bool = False


class Failure(Exception):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class Provider(Protocol):
    identity: tuple[str, str, str, str]

    def stream(self, req: Request) -> AsyncIterator[Part]: ...


def context(
    pairs: list[tuple[str, str]], current: str, budget: int = INPUT_BYTES
) -> list[tuple[str, str]]:
    remaining = budget - SYSTEM_BYTES - len(current.encode()) - OVERHEAD
    if remaining < 0:
        raise Failure("length")
    turns = [("user", current)]
    for question, answer in pairs:  # newest first
        remaining -= len(question.encode()) + len(answer.encode()) + 2 * OVERHEAD
        if remaining < 0:
            break
        turns[0:0] = [("user", question), ("assistant", answer)]
    return turns


def reply(messages: list[tuple[str, str]]) -> str:
    text = messages[-1][1]
    if "青松" in text:
        return "记住了。这次对话里的演示设备叫 **青松**。\n\n接下来可以问我「刚才的设备叫什么？」"
    if any(x in text for x in ("刚才", "上一条", "上一个")):
        if len(messages) < 3:
            return "这段对话还没有已完成的上一轮。先告诉我一件事吧。"
        previous = messages[-3][1]
        if "青松" in previous:
            return "刚才你提到的设备叫 **青松**。这个名字来自本次对话。"
        return "你上一条消息是：\n\n" + previous
    if "记住" in text or "叫" in text:
        return "好的，我会在这次对话里记住它。你可以问我「上一条消息是什么？」"
    if "代码" in text or "Python" in text:
        return """## 用 Python 整理会议要点

先去掉空白项，再按原顺序去重。

```python
def clean_notes(notes: list[str]) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in notes if item.strip()))

print(clean_notes(["复核排期", "确认分工", "复核排期"]))
```

### 运行结果

- 复核排期
- 确认分工

代码只在这里展示，不会执行。"""
    if "邮件" in text:
        return """**主题：周五项目进度同步会**

大家好，

本周五下午 3 点，我们用 30 分钟同步项目进度。请大家提前整理以下内容：

- 本周已完成的工作
- 需要协助解决的问题
- 下周的关键节点

如时间冲突，请提前告知。谢谢大家！"""
    if "计划" in text or "清单" in text:
        return """## 本周工作计划

建议先明确周五要交付的成果，再把任务分配到每天。

1. **周一 · 明确目标** — 列出三项优先任务，确认负责人。
2. **周二至周三 · 集中执行** — 预留两段不被打断的时间。
3. **周四 · 交叉检查** — 邀请同事复核，留出修改时间。
4. **周五 · 交付与复盘** — 发送成果，记录待跟进的问题。

可以先从今天最重要的一件事开始。"""
    if "纪要" in text or "会议" in text:
        return """## 项目周会纪要

**本次结论**　优先完成聊天页面的联调，本周五安排内部演示。

### 待办事项

- **林知夏**　周三前整理演示流程并发给团队。
- **陈屿**　周四前检查页面在手机上的显示效果。
- **全体成员**　周五下午参加演示，集中记录反馈。

### 下次跟进

下周一核对反馈清单，确认优先级和负责人。"""
    return "已收到你的消息。当前是**离线模拟**，我可以演示周计划、会议纪要、邮件和 Python 代码示例。\n\n也可以问我「上一条消息是什么？」体验多轮对话。"


class MockProvider:
    identity = ("mock", "MockProvider", "offline", "script-v1")

    def __init__(self, delay: float = 0.075):
        self.delay = delay

    async def stream(self, req: Request) -> AsyncIterator[Part]:
        text = req.messages[-1][1]
        fault = re.fullmatch(r"/(timeout|429|500|error|empty|length|blocked|protocol)", text)
        if fault:
            code = fault.group(1)
            await asyncio.sleep(self.delay)
            if code in ("length", "error"):
                yield Part("这是一段尚未完成的回答。")
            if code == "protocol":
                return
            yield Part(
                finish={
                    "empty": "stop",
                    "429": "rate_limit",
                    "500": "server",
                    "error": "server",
                }.get(code, code)
            )
            return
        result = reply(req.messages)
        for i in range(0, len(result), 4):
            if req.cancel.is_set():
                raise Failure("cancelled")
            await asyncio.sleep(self.delay)
            yield Part(result[i : i + 4])
        yield Part(finish="stop")


class Disabled:
    identity = ("disabled", "unconfigured", "none", "disabled")

    async def stream(self, req: Request) -> AsyncIterator[Part]:
        yield Part(finish="configuration")
