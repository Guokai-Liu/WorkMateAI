"""Bailian Chat Completions. One SDK request per application attempt."""

import logging
import os
import re
from collections.abc import AsyncIterator
from hashlib import sha256

import httpx2
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    OpenAIError,
)
from openai._streaming import ServerSentEvent, SSEDecoder
from openai.types.chat import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage

from .provider import SYSTEM_PROMPT, AttemptState, Disabled, Failure, Part, Request
from .provider_http import reason_for, retry_after

MODEL = "deepseek-v4.1-flash-1214"
_INSPECTION = {"DataInspectionFailed", "data_inspection_failed"}
# Match the entire configured URL before any URL parser can normalize it.
_ENDPOINT = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\."
    r"(?:cn-beijing|cn-hongkong|us-east-1|ap-southeast-1|eu-central-1|ap-northeast-1)"
    r"\.maas\.aliyuncs\.com/compatible-mode/v1/?"
)


def _inspection(code: object) -> bool:
    return isinstance(code, str) and code in _INSPECTION


def _omit_workspace_url(record: logging.LogRecord) -> bool:
    # HTTPX2 logs the workspace hostname at INFO even when the SDK logs no body.
    return not any(
        isinstance(arg, httpx2.URL) and arg.host.endswith(".maas.aliyuncs.com")
        for arg in record.args or ()
    )


logging.getLogger("httpx2").addFilter(_omit_workspace_url)


def _valid_index(index: object) -> bool:
    # bool and float can compare equal to 0 without being JSON integers.
    return type(index) is int and index == 0


class _Decoder(SSEDecoder):
    # The pinned SDK hides [DONE] and otherwise treats EOF the same way.
    done = False
    call_id: str | None = None

    def decode(self, line: str) -> ServerSentEvent | None:
        event = super().decode(line)
        if event is None:
            return None
        message = event.event in (None, "", "message")
        if event.data == "[DONE]":
            if not message:
                raise Failure("protocol")
            self.done = True
            return event

        # Verify the envelope before SDK coercion, including role, hidden and usage frames.
        data = event.json()
        if not isinstance(data, dict):
            raise Failure("protocol")
        if not message or data.get("error") is not None:
            error = data.get("error", data)
            code = error.get("code") if isinstance(error, dict) else None
            raise Failure("blocked" if _inspection(code) else "protocol")

        call_id = data.get("id")
        if (
            not isinstance(call_id, str)
            or not call_id.strip()
            or not call_id.isprintable()
            or (self.call_id is not None and self.call_id != call_id)
            or data.get("object") != "chat.completion.chunk"
            # No response aliases have been verified for this snapshot.
            or data.get("model") != MODEL
        ):
            raise Failure("protocol")
        choices = data.get("choices")
        if choices == []:
            if not isinstance(data.get("usage"), dict):
                raise Failure("protocol")
        elif (
            not isinstance(choices, list)
            or len(choices) != 1
            or not isinstance(choices[0], dict)
            or not _valid_index(choices[0].get("index"))
        ):
            raise Failure("protocol")
        self.call_id = call_id
        return event


class _ChatClient(AsyncOpenAI):
    def _make_sse_decoder(self) -> _Decoder:
        self.decoder = _Decoder()
        return self.decoder


def _counts(usage: CompletionUsage) -> dict[str, int]:
    values = {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
        "reasoning_tokens": getattr(usage.completion_tokens_details, "reasoning_tokens", None),
        "cached_tokens": getattr(usage.prompt_tokens_details, "cached_tokens", None),
    }
    return {name: n for name, n in values.items() if type(n) is int and n >= 0}


class _Completion:
    def __init__(self) -> None:
        self.finish: str | None = None
        self.usage: dict[str, int] = {}

    def consume(self, chunk: ChatCompletionChunk) -> Part | None:
        if chunk.usage is not None:
            # Each chunk is a snapshot, not a token delta.
            self.usage.update(_counts(chunk.usage))
        if chunk.choices == [] and chunk.usage is not None:
            return Part(usage=self.usage.copy() or None, generated=True)
        if self.finish or not isinstance(chunk.choices, list) or len(chunk.choices) != 1:
            raise Failure("protocol")
        choice = chunk.choices[0]
        delta = choice.delta
        if not _valid_index(choice.index) or delta.role not in (None, "assistant"):
            raise Failure("protocol")
        if delta.tool_calls or delta.function_call:
            raise Failure("protocol")
        if delta.refusal:
            raise Failure("blocked")
        text = delta.content
        if text is not None and not isinstance(text, str):
            raise Failure("protocol")
        # Runner persists each Part immediately. Reject this frame before publishing its text.
        if choice.finish_reason == "content_filter":
            raise Failure("blocked")
        if choice.finish_reason not in (None, "stop", "length"):
            raise Failure("protocol")
        self.finish = choice.finish_reason
        # A hidden first token must stop retries without entering a Part as text.
        if text or getattr(delta, "reasoning_content", None) or self.finish or self.usage:
            return Part(text or "", usage=self.usage.copy() or None, generated=True)
        return None


class BailianProvider:
    model_label = "DeepSeek V4.1 Flash"

    @classmethod
    def configured(cls) -> BailianProvider | Disabled:
        return Disabled()

    def __init__(
        self,
        model: str,
        key: str,
        base_url: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        if (
            transport is None
            or model != MODEL
            or not _ENDPOINT.fullmatch(base_url)
            or not re.fullmatch(r"[!-~]+", key)
            or "OPENAI_CUSTOM_HEADERS" in os.environ
        ):
            raise Failure("configuration")
        self._base = base_url.removesuffix("/")
        self._key = key
        self._transport = transport
        scope = f"bailian-chat-v1:{model}:{self._base}:thinking=false"
        self.identity = ("real", "BailianProvider", model, sha256(scope.encode()).hexdigest()[:16])

    async def stream(self, req: Request) -> AsyncIterator[Part]:
        if req.cancel.is_set():
            raise Failure("cancelled")
        if req.model_alias != MODEL or "OPENAI_CUSTOM_HEADERS" in os.environ:
            raise Failure("configuration")
        req = req.bounded()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend({"role": role, "content": text} for role, text in req.messages)
        result = _Completion()
        state = req.attempt_state or AttemptState()

        async def observe(response: httpx2.Response) -> None:
            # HTTPX2 invokes this before the SDK reads any body, including error bodies.
            if response.is_success:
                # Even a heartbeat or an incomplete SSE frame is unsafe to replay.
                state.retry_blocked = True
            else:
                state.failure = Failure(
                    reason_for(response.status_code),
                    retry_after(response.headers.get("Retry-After")),
                )

        try:
            async with _ChatClient(
                api_key=self._key,
                base_url=self._base,
                organization="",
                project="",
                admin_api_key="",
                webhook_secret="",
                max_retries=0,
                timeout=req.timeout,
                http_client=httpx2.AsyncClient(
                    transport=self._transport,
                    event_hooks={"response": [observe]},
                    trust_env=False,
                    follow_redirects=False,
                    timeout=req.timeout,
                ),
            ) as client:
                try:
                    stream = await client.chat.completions.create(
                        messages=messages,
                        model=MODEL,
                        stream=True,
                        stream_options={"include_usage": True},
                        max_tokens=req.output_budget,
                        extra_body={"enable_thinking": False},
                    )
                except APIStatusError as exc:
                    # Refine the status before client cleanup can mask the SDK exception.
                    if exc.status_code == 400 and _inspection(exc.code):
                        state.failure = Failure("blocked")
                    elif state.failure is None:
                        await observe(exc.response)
                    raise
                async with stream:
                    media_type = stream.response.headers.get("content-type", "").partition(";")[0]
                    if media_type.strip().lower() != "text/event-stream":
                        raise Failure("protocol")
                    async for chunk in stream:
                        if req.cancel.is_set():
                            raise Failure("cancelled")
                        part = result.consume(chunk)
                        if part:
                            yield part
                if not client.decoder.done or not result.finish:
                    raise Failure("protocol")
        except APITimeoutError, TimeoutError, httpx2.TimeoutException:
            raise state.failure or Failure("timeout") from None
        except APIConnectionError, OSError, httpx2.TransportError:
            raise state.failure or Failure("network") from None
        except APIError as exc:
            raise state.failure or Failure(
                "blocked" if _inspection(exc.code) else "protocol"
            ) from None
        except (
            OpenAIError,
            httpx2.InvalidURL,
            RuntimeError,
            ValueError,
            AttributeError,
            TypeError,
            LookupError,
        ):
            raise state.failure or Failure("protocol") from None
        yield Part(finish=result.finish, usage=result.usage or None)
