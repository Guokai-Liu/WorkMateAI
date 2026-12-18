"""One graph and private checkpoint per short-lived, read-only extraction."""

import asyncio
import time
from collections.abc import Callable
from typing import TypedDict

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import policy_rules as rules

TURN_SECONDS = 8


class State(TypedDict, total=False):
    proposal: dict
    observations: list[dict]
    draft: str
    valid: bool
    attempts: int
    accepted: bool


class Flow:
    def __init__(self, rid: str, read: Callable[[], rules.Source], guided: bool):
        self.read = read
        self.guided = guided
        self.config = {"configurable": {"thread_id": rid}, "recursion_limit": 12}
        self.trace: list[dict] = []
        self.calls = 0
        self.executed = set()
        self.candidate: AIMessage | None = None
        self.status = "running"
        self.graph = None
        self.tick = time.perf_counter()

    def log(self, node: str, outcome: str = "ok") -> None:
        now = time.perf_counter()
        self.trace.append(
            {
                "seq": len(self.trace) + 1,
                "node": node,
                "outcome": outcome,
                "calls": self.calls,
                "elapsed_ms": round((now - self.tick) * 1000, 2),
            }
        )
        self.tick = now

    def compile(self):
        async def evidence(state: State):
            self.read()
            self.log("evidence")
            return {"attempts": 0}

        async def propose(state: State):
            proposal = rules.propose(self.read().text)
            if proposal.tool_calls:
                try:
                    rules.approved(proposal, self.read().text)
                except ValueError:
                    self.log("proposal", "invalid")
                    raise
            self.log("proposal", "ok" if proposal.tool_calls else "missing")
            return {"proposal": proposal.model_dump()}

        async def tools(state: State):
            message = AIMessage.model_validate(state["proposal"])
            batch = rules.approved(message, self.read().text)
            replies = []
            for call in batch:
                self.read()
                name = call["name"]
                if self.calls >= 2 or name in self.executed:
                    raise ValueError
                self.calls += 1
                self.executed.add(name)
                reply = await rules.TOOLS[name].ainvoke(call)
                if not isinstance(reply, ToolMessage) or reply.tool_call_id != call["id"]:
                    raise ValueError
                replies.append(reply.model_dump())
                self.log(name)
            return {"observations": replies}

        async def draft(state: State):
            attempt = state["attempts"] + 1
            if attempt > 2:
                raise ValueError
            candidate = rules.extract(
                self.read(),
                AIMessage.model_validate(state["proposal"]),
                [ToolMessage.model_validate(r) for r in state["observations"]],
                self.guided and attempt == 1,
            )
            if (
                candidate.tool_calls
                or candidate.invalid_tool_calls
                or candidate.additional_kwargs
                or type(candidate.content) is not str
                or len(candidate.content) > 8192
            ):
                raise ValueError
            self.log("draft" if attempt == 1 else "repair")
            return {"draft": candidate.content, "attempts": attempt}

        async def check(state: State):
            material = self.read()
            try:
                rules.verify(material, AIMessage(content=state["draft"]))
            except ValueError:
                self.log("verify", "invalid")
                return {"valid": False}
            self.log("verify")
            return {"valid": True}

        def route(state: State):
            if not state["valid"]:
                return "draft" if state["attempts"] < 2 else "stop"
            return "review" if self.guided or state["attempts"] > 1 else "accept"

        async def review(state: State):
            # LangGraph re-enters this node on resume. Nothing irreversible before interrupt.
            decision = interrupt("check_verified_excerpts")
            self.read()
            self.log("review", "confirmed" if decision == "accept" else "abandoned")
            return {"accepted": decision == "accept"}

        async def accept(state: State):
            rules.verify(self.read(), AIMessage(content=state["draft"]))
            self.read()
            self.log("accept")
            return {"accepted": True}

        async def stop(state: State):
            self.log("stop", "rejected")
            return {"accepted": False}

        graph = StateGraph(State)
        for node in (evidence, propose, tools, draft, check, review, accept, stop):
            graph.add_node(node.__name__, node)
        graph.add_edge(START, "evidence")
        graph.add_edge("evidence", "propose")
        graph.add_conditional_edges(
            "propose",
            lambda s: "tools" if s["proposal"]["tool_calls"] else "stop",
            ["tools", "stop"],
        )
        graph.add_edge("tools", "draft")
        graph.add_edge("draft", "check")
        graph.add_conditional_edges("check", route, ["draft", "review", "accept", "stop"])
        graph.add_conditional_edges(
            "review", lambda s: "accept" if s["accepted"] else "stop", ["accept", "stop"]
        )
        graph.add_edge("accept", END)
        graph.add_edge("stop", END)
        return graph.compile(checkpointer=InMemorySaver())

    async def drive(self, decision: str | None = None) -> None:
        self.tick = time.perf_counter()
        self.candidate = None
        try:
            if decision is None:
                self.graph = self.compile()
            async with asyncio.timeout(TURN_SECONDS):
                state = await self.graph.ainvoke(
                    {} if decision is None else Command(resume=decision), self.config
                )
            if state.get("__interrupt__") or state.get("accepted"):
                candidate = AIMessage(content=state["draft"])
                rules.verify(self.read(), candidate)
                self.read()
                self.candidate = candidate
                if state.get("__interrupt__"):
                    self.log("review", "paused")
                    self.status = "paused"
                else:
                    self.status = "completed"
            else:
                self.status = "abandoned" if decision == "abandon" else "stopped"
        except asyncio.CancelledError:
            self.status = "stopped"
            raise
        except Exception:  # noqa: BLE001 - no tool or checkpoint details may escape to SSE
            self.log("stop", "rejected")
            self.status = "stopped"
        finally:
            if self.status != "paused":
                self.graph = None
