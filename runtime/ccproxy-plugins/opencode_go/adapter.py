from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from starlette.requests import ClientDisconnect

from ccproxy.services.adapters.base import BaseAdapter

from .billing import BillingLatch, usage_rejection
from .credentials import read_key
from .protocol import MESSAGES_URL, MODEL_PREFIX, USAGE_URL, USER_AGENT

logger = logging.getLogger(__name__)
_SESSION_HEADERS = ("x-claude-code-session-id", "x-opencode-session", "session-id")
_SESSION_ID = re.compile(r"[A-Za-z0-9._:/-]{1,256}")
_USAGE_STOP = "[claude-codex] OpenCode Go の枠を使い切ったか確認できないため送信を止めました"
_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max", "ultra")
_EFFORT_RANK = {effort: rank for rank, effort in enumerate(_EFFORTS)}
_DRAIN_TIMEOUT_SECONDS = 120
_KEEPALIVE_SECONDS = 20.0
_PING_FRAME = b'event: ping\ndata: {"type": "ping"}\n\n'
_UPSTREAM_SILENT_UNVERIFIED = "upstream_silent_timeout_unverified"
_SILENT_ERROR_FRAME = (b'event: error\ndata: {"type": "error", "error": {"type": "api_error", '
                       b'"message": "OpenCode Go upstream sent nothing before the proxy read timeout"}}\n\n')
_CLIENT_CANCEL_UNVERIFIED = "client_cancel_unverified"
_UPSTREAM_DISCONNECT_UNVERIFIED = "upstream_disconnect_unverified"
_DISCONNECT_ERROR_FRAME = (b'event: error\ndata: {"type": "error", "error": {"type": "api_error", '
                           b'"message": "OpenCode Go upstream connection dropped mid-response"}}\n\n')
_UPSTREAM_ERROR_UNVERIFIED = "upstream_error_unverified"


def _session_id(request: Request) -> str:
    for name in _SESSION_HEADERS:
        values = request.headers.getlist(name)
        if values:
            return values[0] if len(values) == 1 and _SESSION_ID.fullmatch(values[0]) else ""
    return ""


def _effort_name(value: Any) -> str:
    if value is None:
        return "unspecified"
    return value if isinstance(value, str) and value in _EFFORTS else "invalid"


class _ManagedStream(StreamingResponse):
    def __init__(
        self, upstream: httpx.Response, client: httpx.AsyncClient, *,
        verify_billing: Callable[[Any], None], record_unverified: Callable[[str], None],
        drains: set[asyncio.Task[None]], **kwargs: Any,
    ):
        self.upstream = upstream
        self.client = client
        self.closed = False
        self.verify_billing = verify_billing
        self.record_unverified = record_unverified
        self.drains = drains
        self._frames = self._read_frames()
        self._pending: asyncio.Task[list[str]] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._last_usage: dict[str, Any] | None = None
        self._final_usage: dict[str, Any] | None = None
        self._settled = False
        self._terminal = False
        super().__init__(self._chunks(), **kwargs)

    def _settle(self, usage: dict[str, Any] | None, unverified_reason: str | None = None) -> None:
        if self._settled:
            return
        self._settled = True
        if usage is None and unverified_reason is not None:
            self.record_unverified(unverified_reason)
        else:
            self.verify_billing(usage)

    async def _read_frames(self) -> AsyncIterator[list[str]]:
        lines: list[str] = []
        async for line in self.upstream.aiter_lines():
            if line:
                lines.append(line)
            elif lines:
                yield lines
                lines = []
        if lines:
            yield lines

    async def _next_frame(self) -> list[str]:
        # A downstream disconnect cancels the consumer. Keep the one pending
        # upstream read alive so the drain can resume the same iterator.
        if self._pending is None:
            self._pending = asyncio.create_task(anext(self._frames))
        try:
            lines = await asyncio.shield(self._pending)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._pending = None
            raise
        self._pending = None
        return lines

    async def _close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self._pending is not None:
                self._pending.cancel()
                await asyncio.gather(self._pending, return_exceptions=True)
        finally:
            try:
                await self.upstream.aclose()
            finally:
                await self.client.aclose()

    def _start_drain(self) -> None:
        if self.closed or self._drain_task is not None:
            return
        self._drain_task = asyncio.create_task(self._drain())
        self.drains.add(self._drain_task)
        self._drain_task.add_done_callback(self.drains.discard)

    async def _drain_frames(self) -> None:
        while not self._terminal:
            self._observe(await self._next_frame(), disconnected=True)

    async def _drain(self) -> None:
        try:
            if not self._settled:
                await asyncio.wait_for(self._drain_frames(), timeout=_DRAIN_TIMEOUT_SECONDS)
        except (StopAsyncIteration, asyncio.TimeoutError, httpx.HTTPError, httpx.StreamError, OSError):
            pass
        finally:
            self._settle(self._final_usage, _CLIENT_CANCEL_UNVERIFIED)
            try:
                await self._close()
            except (httpx.HTTPError, OSError):
                logger.error("OpenCode Go could not close the detached upstream stream")

    async def _next_frame_or_ping(self) -> list[str] | None:
        """Next upstream frame, or None when upstream stayed silent for one keepalive interval.

        OpenCode Go does not stream reasoning, so a long think is pure silence; Claude Code
        drops a stream after 300 s without bytes. The pending upstream read is shielded, so
        a timeout here does not cancel it and the next call resumes the same read."""
        if self._pending is None:
            self._pending = asyncio.create_task(anext(self._frames))
        done, _ = await asyncio.wait({self._pending}, timeout=_KEEPALIVE_SECONDS)
        if not done:
            return None
        return await self._next_frame()

    async def _chunks(self) -> AsyncIterator[bytes]:
        started = False
        try:
            while not self._terminal:
                lines = await self._next_frame_or_ping() if started else await self._next_frame()
                if lines is None:
                    yield _PING_FRAME
                    continue
                started = True
                for chunk in self._frame(lines):
                    yield chunk
        except StopAsyncIteration:
            pass
        except httpx.ReadTimeout:
            # Pings keep the client waiting, so a silent upstream now ends on the read timeout instead of
            # a client cancel. Treat it like that cancel (record, no latch) and tell the client.
            self._settle(self._final_usage, _UPSTREAM_SILENT_UNVERIFIED)
            yield _SILENT_ERROR_FRAME
        except (httpx.ReadError, httpx.RemoteProtocolError):
            # Only a dropped connection after the 200 response started (ReadError, RemoteProtocolError).
            # StreamError and local/config TransportErrors are programming or setup faults: they still latch.
            # Billing cannot be confirmed, but a network blip is not evidence of paid usage: record it
            # like a client cancel (no latch). A final usage already seen is still verified as usual.
            self._settle(self._final_usage, _UPSTREAM_DISCONNECT_UNVERIFIED)
            yield _DISCONNECT_ERROR_FRAME
        except (asyncio.CancelledError, GeneratorExit):
            self._start_drain()
            raise
        finally:
            if self._drain_task is None:
                try:
                    self._settle(self._last_usage)
                finally:
                    await self._close()

    def _observe(self, lines: list[str], *, disconnected: bool = False) -> dict[str, Any]:
        try:
            data = json.loads("\n".join(line[5:].lstrip(" ") for line in lines if line.startswith("data:")))
        except ValueError:
            data = None
        event = data if isinstance(data, dict) else {}
        event_name = next((line[6:].strip() for line in lines if line.startswith("event:")), "")
        kind = "error" if event_name == "error" else event.get("type", event_name)
        usage = event.get("usage")
        if kind == "message_delta" and isinstance(usage, dict):
            self._last_usage = usage
            opencode = usage.get("opencode")
            has_source = isinstance(opencode, dict) and "billing_source" in opencode
            delta = event.get("delta")
            final = isinstance(delta, dict) and delta.get("stop_reason") is not None
            if final or has_source:
                self._final_usage = usage
            if final and has_source:
                self._settle(usage)
        elif kind == "message_stop":
            self._terminal = True
            if disconnected:
                self._settle(self._final_usage, _CLIENT_CANCEL_UNVERIFIED)
            else:
                self._settle(self._last_usage)
        elif kind == "error":
            self._terminal = True
            self._settle(usage if isinstance(usage, dict) else self._final_usage, _UPSTREAM_ERROR_UNVERIFIED)
        return event

    def _frame(self, lines: list[str]) -> list[bytes]:
        # Upstream frames pass through unchanged. Effort adjustments are reported only in the
        # x-claude-codex-* response headers and the proxy log, never in the model's own text
        # (text there would be re-sent as history every turn and leak into subagent/Workflow results).
        self._observe(lines)
        return [("\n".join(lines) + "\n\n").encode("utf-8")]

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        # Monitor receive even on ASGI 2.4, where a send failure alone would
        # detect a disconnect only when the next upstream frame arrives.
        delivery = asyncio.create_task(self.stream_response(send))
        disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait((delivery, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if delivery in done:
                try:
                    delivery.result()
                except OSError as error:
                    raise ClientDisconnect() from error
            else:
                disconnect.result()
        finally:
            delivery.cancel()
            disconnect.cancel()
            try:
                await asyncio.gather(delivery, disconnect, return_exceptions=True)
            finally:
                self._start_drain()


class OpenCodeGoAdapter(BaseAdapter):
    def __init__(self, config: Any, **kwargs: Any):
        super().__init__(config, **kwargs)
        self.billing_latch = BillingLatch(config.latch_file)
        self._drains: set[asyncio.Task[None]] = set()

    async def handle_request(self, request: Request) -> Response | StreamingResponse:
        blocked = self._check_latch()
        if blocked is not None:
            return blocked
        session_id = _session_id(request)
        if not session_id:
            return self._error(400, "OpenCode Go の送信には有効なセッション ID が必要です。")
        try:
            data = json.loads(await request.body())
        except (ValueError, TypeError):
            return self._error(400, "リクエストの JSON が不正です。")
        if not isinstance(data, dict):
            return self._error(400, "リクエストはオブジェクトで指定してください。")
        selected = data.get("model")
        if not isinstance(selected, str):
            return self._error(400, "モデル ID が必要です。")
        model_id = selected.removeprefix(MODEL_PREFIX)
        limits = self.config.model_limits.get(MODEL_PREFIX + model_id)
        if limits is None or not any(card.id == model_id for card in self.config.models_endpoint):
            return self._error(400, "登録されていない OpenCode Go モデルです。")
        max_tokens = data.get("max_tokens")
        if type(max_tokens) is not int or max_tokens <= 0:
            return self._error(400, "max_tokens には正の整数が必要です。")
        stream = data.get("stream", False)
        if not isinstance(stream, bool):
            return self._error(400, "stream には真偽値が必要です。")
        try:
            payload, requested_effort, reasons = self._payload(data, model_id, limits)
        except ValueError:
            return self._error(400, "会話内の system 制御または output_config を変換できません。")
        try:
            api_key = self._api_key()
        except (OSError, ValueError):
            return self._error(503, "OpenCode Go の暗号化 API キーを読み取れません。")
        if not api_key:
            return self._error(503, "OpenCode Go の API キーを登録してください。")

        client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.timeout_seconds, connect=10.0),
            follow_redirects=False,
        )
        upstream: httpx.Response | None = None
        handed_off = False
        post_started = False
        try:
            headers = {"authorization": f"Bearer {api_key}", "user-agent": USER_AGENT}
            denied = await self._check_usage(client, headers)
            if denied is not None:
                return denied

            sent_effort = _effort_name(payload.get("output_config", {}).get("effort"))
            corrected = requested_effort != sent_effort
            if corrected:
                reasons.append("unsupported_effort")
            observation = {
                "requested_model": selected,
                "sent_model": model_id,
                "requested_effort": requested_effort,
                "sent_effort": sent_effort,
                "reasons": reasons,
            }
            agent_id = request.headers.get("x-claude-code-agent-id", "")
            if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", agent_id):
                observation["agent_id"] = agent_id
            upstream_request = client.build_request(
                "POST", MESSAGES_URL,
                headers={**headers, "x-opencode-session": session_id, "anthropic-version": "2023-06-01"},
                json=payload,
            )
            # Another response can close the latch while this request checks usage.
            blocked = self._check_latch()
            if blocked is not None:
                return blocked
            logger.warning("opencode_go_selection %s", json.dumps(observation, sort_keys=True))
            post_started = True
            upstream = await client.send(upstream_request, stream=stream)
            if upstream.status_code != 200:
                status = upstream.status_code if 400 <= upstream.status_code <= 599 else 502
                return self._error(status, f"OpenCode Go が HTTP {upstream.status_code} を返しました。")
            safe_headers = {
                name: value for name, value in upstream.headers.items()
                if name.lower() in {"request-id", "x-request-id", "retry-after"}
            }
            safe_headers.update({
                "x-claude-codex-requested-model": selected,
                "x-claude-codex-sent-model": model_id,
                "x-claude-codex-requested-effort": requested_effort,
                "x-claude-codex-sent-effort": sent_effort,
                "x-claude-codex-adjustment": ",".join(reasons) or "unchanged",
            })
            if stream:
                if upstream.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                    self.billing_latch.verify(None, model_id)
                    return self._error(502, "OpenCode Go のストリーミング応答形式が不正です。")
                response = _ManagedStream(
                    upstream, client, verify_billing=lambda usage: self.billing_latch.verify(usage, model_id),
                    record_unverified=lambda reason: self.billing_latch.record_unverified(model_id, session_id, reason),
                    drains=self._drains, media_type="text/event-stream", headers=safe_headers,
                )
                handed_off = True
                return response

            content = await upstream.aread()
            try:
                message = json.loads(content)
            except ValueError:
                message = None
            self.billing_latch.verify(message.get("usage") if isinstance(message, dict) else None, model_id)
            return Response(content=content, media_type="application/json", headers=safe_headers)
        except (httpx.HTTPError, httpx.StreamError) as error:
            if post_started and not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
                self.billing_latch.verify(None, model_id)
            if isinstance(error, httpx.TimeoutException):
                return self._error(504, "OpenCode Go への接続がタイムアウトしました。")
            return self._error(503, "OpenCode Go への接続に失敗しました。")
        finally:
            if not handed_off:
                try:
                    if upstream is not None:
                        await upstream.aclose()
                finally:
                    await client.aclose()

    async def handle_streaming(self, request: Request, endpoint: str, **kwargs: Any) -> Response | StreamingResponse:
        return await self.handle_request(request)

    async def cleanup(self) -> None:
        await asyncio.gather(*self._drains, return_exceptions=True)

    def _api_key(self) -> str:
        key = os.environ.get("OPENCODE_GO_API_KEY", "").strip()
        if key:
            return key
        try:
            return read_key(Path(self.config.key_file).expanduser())
        except FileNotFoundError:
            return ""

    def _check_latch(self) -> Response | None:
        try:
            if self.billing_latch.blocked():
                return self._error(503, "OpenCode Go の課金ラッチが作動しているため送信を止めました。")
        except OSError:
            return self._error(503, "OpenCode Go の課金状態を保存・確認できないため送信を止めました。")
        return None

    async def _check_usage(self, client: httpx.AsyncClient, headers: dict[str, str]) -> Response | None:
        status, resets = 503, "unknown"
        try:
            reply = await client.get(USAGE_URL, headers=headers)
            if reply.status_code in (200, 429):
                if reply.status_code == 429:
                    status = 429
                rejection = usage_rejection(reply.json())
                if reply.status_code == 200 and rejection is None:
                    return None
                if rejection is not None and rejection[0] == 429:
                    status, resets = rejection
        except (httpx.HTTPError, ValueError):
            pass
        return self._error(status, f"{_USAGE_STOP} (resetsAt={resets})")

    @staticmethod
    def _normalize_inline_controls(payload: dict[str, Any]) -> None:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return
        following_user = False
        normalized = []
        effort_found = False
        latest_effort = None
        for message in reversed(messages):
            if not isinstance(message, dict):
                normalized.append(message)
                continue
            role = message.get("role")
            if role == "user":
                following_user = True
            if role != "system":
                normalized.append(message)
                continue
            if set(message) - {"role", "content", "output_config", "cache_control", "clear_at"}:
                raise ValueError("unsupported_system_control")
            clear_at = message.get("clear_at")
            if clear_at not in (None, "next_user_message"):
                raise ValueError("unsupported_system_expiry")
            config = message.get("output_config", {})
            if not isinstance(config, dict) or set(config) - {"effort"}:
                raise ValueError("unsupported_inline_output_config")
            if clear_at == "next_user_message" and following_user:
                continue
            if "effort" in config and not effort_found:
                latest_effort = config["effort"]
                effort_found = True
            content = message.get("content")
            if content in (None, "", []):
                continue
            normalized.append({name: value for name, value in message.items() if name not in {"output_config", "clear_at"}})
        payload["messages"] = list(reversed(normalized))
        if effort_found:
            output_config = payload.get("output_config", {})
            if not isinstance(output_config, dict):
                raise ValueError("unsupported_output_config")
            payload["output_config"] = {**output_config, "effort": latest_effort}

    @staticmethod
    def _payload(data: dict[str, Any], model_id: str, limits: Any) -> tuple[dict[str, Any], str, list[str]]:
        accepted = {
            "messages", "system", "tools", "tool_choice", "stream", "max_tokens",
            "thinking", "output_config", "stop_sequences",
        }
        payload = {name: value for name, value in data.items() if name in accepted}
        payload["model"] = model_id
        reasons = []
        if "tools" in payload:
            tools = payload["tools"]
            allowed = [
                tool for tool in tools
                if isinstance(tool, dict) and isinstance(tool.get("input_schema"), dict)
                and tool.get("type") in (None, "custom")
            ] if isinstance(tools, list) else []
            if allowed != tools:
                reasons.append("unsupported_tools_filtered")
                if allowed:
                    payload["tools"] = allowed
                else:
                    payload.pop("tools")
                    payload.pop("tool_choice", None)
        OpenCodeGoAdapter._normalize_inline_controls(payload)
        maximum = min(payload["max_tokens"], limits.max_output_tokens)
        payload["max_tokens"] = maximum
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            budget = thinking.get("budget_tokens")
            if type(budget) is int and budget >= maximum:
                if maximum == 1:
                    raise ValueError("no space for a thinking budget")
                payload["thinking"] = {**thinking, "budget_tokens": maximum - 1}

        config = payload.pop("output_config", {})
        if not isinstance(config, dict):
            raise ValueError("unsupported_output_config")
        effort = config.get("effort")
        requested = _effort_name(effort)
        output_config = {"format": config["format"]} if "format" in config else {}
        if effort is not None and effort not in limits.efforts:
            rank = _EFFORT_RANK.get(requested, _EFFORT_RANK["high"])
            # The ordered candidates make equal distances prefer lower effort.
            candidates = (candidate for candidate in _EFFORTS if candidate in limits.efforts)
            effort = min(candidates, key=lambda candidate: abs(_EFFORT_RANK[candidate] - rank), default=None)
        if effort is not None:
            output_config["effort"] = effort
        if output_config:
            payload["output_config"] = output_config
        return payload, requested, reasons

    @staticmethod
    def _error(status: int, message: str) -> Response:
        error_type = {400: "invalid_request_error", 429: "rate_limit_error"}.get(status, "api_error")
        return Response(
            content=json.dumps({"type": "error", "error": {"type": error_type, "message": message}}, ensure_ascii=False),
            status_code=status, media_type="application/json",
        )
