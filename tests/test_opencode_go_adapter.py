from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import Request


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "runtime" / "ccproxy-plugins" / "opencode_go"
PROFILE = json.loads((ROOT / "runtime" / "models.json").read_text(encoding="utf-8"))["backends"]["opencodego"]
MODEL = PROFILE["defaultModel"]
TOKEN = "opencode-go-fixture-not-a-key"
SESSION = (b"x-claude-code-session-id", b"synthetic-session")
RESET = "2026-11-27T12:00:00.000Z"
USAGE_PATH = "/inference/go/v1/usage"
MESSAGES_PATH = "/inference/go/anthropic/v1/messages"
PROBE_HEADERS = {"x-opencode-log-id": "synthetic-log-id", "x-zen-model": "glm-5.3"}


def _load_adapter():
    names = ["ccproxy", "ccproxy.services", "ccproxy.services.adapters", "ccproxy.services.adapters.base"]
    modules = {name: ModuleType(name) for name in names}
    package = ModuleType("test_opencode_go_plugin")
    package.__path__ = [str(PLUGIN)]

    class BaseAdapter:
        def __init__(self, config, **kwargs):
            self.config = config

    modules[names[-1]].BaseAdapter = BaseAdapter
    with patch.dict(sys.modules, {**modules, package.__name__: package}):
        spec = importlib.util.spec_from_file_location(package.__name__ + ".adapter", PLUGIN / "adapter.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, sys.modules[package.__name__ + ".credentials"]


ADAPTER, CREDENTIALS = _load_adapter()


def _request(headers=(SESSION,), **updates):
    payload = {"model": MODEL, "messages": [{"role": "user", "content": "合成の試験文"}], "max_tokens": 64000}
    payload.update(updates)
    request = Request({
        "type": "http", "method": "POST", "path": "/router/v1/messages",
        "headers": [(b"authorization", b"Bearer unrelated-proxy-secret"), *headers],
    })
    request._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return request


def _adapter(tmp_path):
    return ADAPTER.OpenCodeGoAdapter(config=SimpleNamespace(
        models_endpoint=[SimpleNamespace(id=model.removeprefix("opencode-go/")) for model in PROFILE["availableModels"]],
        model_limits={model: SimpleNamespace(max_output_tokens=limits["maxOutputTokens"], efforts=limits["efforts"])
                      for model, limits in PROFILE["modelLimits"].items()},
        key_file=tmp_path / "opencode-go.dpapi",
        latch_file=tmp_path / "state" / "opencode-go-billing-latch.json",
        timeout_seconds=1.0,
    ))


def _meters(**updates):
    meters = {name: {"status": "ok", "resetsAt": RESET} for name in ("rolling", "weekly", "monthly")}
    return {"usage": {**meters, **updates}}


def _message(source="go"):
    usage = {"input_tokens": 11, "output_tokens": 2}
    if source is not None:
        usage["opencode"] = {
            "billing_source": source, "list_cost": 0.1, "allowance": 0.005,
            "tokens": {"input": 11, "output": 2, "reasoning": 0},
        }
    return {"type": "message", "content": [{"type": "text", "text": "合成応答"}], "usage": usage}


@pytest.fixture
def mock_provider(monkeypatch):
    original = httpx.AsyncClient
    monkeypatch.setenv("OPENCODE_GO_API_KEY", TOKEN)

    def mock(handler):
        clients = []
        calls = []

        async def transport(request):
            calls.append(request)
            assert request.url.scheme == "https" and request.url.host == "opencode.ai"
            result = handler(request)
            return await result if asyncio.iscoroutine(result) else result

        def create(**kwargs):
            client = original(transport=httpx.MockTransport(transport), **kwargs)
            clients.append(client)
            return client

        monkeypatch.setattr(ADAPTER.httpx, "AsyncClient", create)
        return calls, clients

    return mock


def _call(adapter, request):
    return asyncio.run(adapter.handle_request(request))


@pytest.mark.parametrize("headers", [
    (), ((b"x-request-id", b"single-request"),), ((SESSION[0], b" "),),
    ((SESSION[0], b"invalid session"),), (SESSION, (SESSION[0], b"different-session")),
])
def test_requires_a_valid_session_before_any_http(tmp_path, mock_provider, headers):
    calls, _ = mock_provider(lambda request: pytest.fail("sent without a session"))
    response = _call(_adapter(tmp_path), _request(headers))
    assert response.status_code == 400
    assert calls == []


@pytest.mark.parametrize("header", [SESSION[0], b"x-opencode-session", b"session-id"])
def test_uses_stable_session_and_own_user_agent(tmp_path, mock_provider, header):
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=_meters())
        return httpx.Response(200, json=_message())

    calls, clients = mock_provider(handler)
    adapter = _adapter(tmp_path)
    for text in ("initial", "continued"):
        response = _call(adapter, _request(((header, b"same-conversation"),),
                                           messages=[{"role": "user", "content": text}]))
        assert response.status_code == 200
    assert [request.url.path for request in calls] == [USAGE_PATH, MESSAGES_PATH] * 2
    assert all(request.headers["authorization"] == "Bearer " + TOKEN for request in calls)
    assert all(request.headers["user-agent"] == "claude-codex/0.1.0" for request in calls)
    assert [request.headers["x-opencode-session"] for request in calls if request.method == "POST"] == [
        "same-conversation", "same-conversation",
    ]
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("meter", ["rolling", "weekly", "monthly"])
def test_each_rate_limited_meter_blocks_post_and_shows_reset(tmp_path, mock_provider, meter):
    calls, clients = mock_provider(lambda request: httpx.Response(
        200, json=_meters(**{meter: {"status": "rate-limited", "resetsAt": RESET}})))
    response = _call(_adapter(tmp_path), _request())
    assert response.status_code == 429
    assert json.loads(response.body)["error"]["message"] == (
        "[claude-codex] OpenCode Go の枠を使い切ったか確認できないため送信を止めました "
        f"(resetsAt={RESET})"
    )
    assert [(request.method, request.url.path) for request in calls] == [("GET", USAGE_PATH)]
    assert clients[0].is_closed


@pytest.mark.parametrize("reply", [
    (401, _meters()), (403, _meters()), (503, _meters()), (302, _meters()),
    (200, {}), (200, _meters(weekly=None)), (200, _meters(monthly={"status": "unavailable"})),
    (200, "<invalid JSON>"),
])
def test_unverified_usage_blocks_post(tmp_path, mock_provider, reply):
    status, body = reply
    calls, _ = mock_provider(lambda request: httpx.Response(
        status, content=body if isinstance(body, str) else json.dumps(body),
        headers={"location": "https://example.invalid/redirect"}))
    response = _call(_adapter(tmp_path), _request())
    assert response.status_code == 503
    assert "resetsAt=unknown" in json.loads(response.body)["error"]["message"]
    assert [(request.method, request.url.path) for request in calls] == [("GET", USAGE_PATH)]


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_usage_transport_failure_blocks_post(tmp_path, mock_provider, failure):
    def handler(request):
        raise failure("private transport details", request=request)

    calls, clients = mock_provider(handler)
    response = _call(_adapter(tmp_path), _request())
    assert response.status_code == 503 and b"resetsAt=unknown" in response.body
    assert b"private transport details" not in response.body
    assert [(request.method, request.url.path) for request in calls] == [("GET", USAGE_PATH)]
    assert clients[0].is_closed


@pytest.mark.parametrize("failure,status,latched", [
    (httpx.ReadTimeout, 504, True),
    (httpx.RemoteProtocolError, 503, True),
    (httpx.ConnectError, 503, False),
    (httpx.ConnectTimeout, 504, False),
])
def test_post_failure_latches_only_if_upstream_could_have_accepted(tmp_path, mock_provider, failure, status, latched):
    posts = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=_meters())
        posts.append(request)
        if len(posts) == 1:
            raise failure("synthetic transport failure", request=request)
        return httpx.Response(200, json=_message())

    calls, clients = mock_provider(handler)
    adapter = _adapter(tmp_path)
    response = _call(adapter, _request(stream=True))
    assert response.status_code == status and clients[0].is_closed
    latch = adapter.config.latch_file
    assert latch.exists() == latched
    assert [request.method for request in calls] == ["GET", "POST"]
    if latched:
        assert json.loads(latch.read_text(encoding="utf-8"))["billing_source"] == "unknown"
        assert _call(_adapter(tmp_path), _request()).status_code == 503
        assert len(calls) == 2
    else:
        assert _call(adapter, _request()).status_code == 200
        assert [request.method for request in calls] == ["GET", "POST", "GET", "POST"]


def test_unwritable_state_at_initialization_keeps_requests_blocked_after_restart(tmp_path, mock_provider, monkeypatch):
    writes = []

    def deny_probe(*, dir):
        writes.append(dir)
        raise PermissionError("synthetic directory ACL")

    monkeypatch.setitem(ADAPTER.BillingLatch.__init__.__globals__, "TemporaryFile", deny_probe)
    calls, _ = mock_provider(lambda request: pytest.fail("sent with unwritable state"))
    for _ in range(2):
        adapter = _adapter(tmp_path)
        assert _call(adapter, _request()).status_code == 503
        assert _call(adapter, _request(())).status_code == 503
        assert not adapter.config.latch_file.exists()
    assert writes == [tmp_path / "state"] * 2 and calls == []


@pytest.mark.parametrize("model,requested,sent", [
    ("qwen3.8-max", "high", "medium"),
    ("qwen3.8-max", "max", "xhigh"),
    ("glm-5.3", "medium", "low"),
    ("glm-5.3", "xhigh", "high"),
    ("glm-5.3", "none", "low"),
    ("glm-5.3", "ultra", "max"),
    ("kimi-k3", "low", "max"),
])
def test_unsupported_effort_uses_nearest_allowed_value(tmp_path, mock_provider, model, requested, sent):
    calls, _ = mock_provider(lambda request: httpx.Response(
        200, json=_meters() if request.method == "GET" else _message()))
    response = _call(_adapter(tmp_path), _request(
        model="opencode-go/" + model, output_config={"effort": requested}))
    assert response.status_code == 200
    assert json.loads(calls[-1].content)["output_config"] == {"effort": sent}
    assert response.headers["x-claude-codex-requested-effort"] == requested
    assert response.headers["x-claude-codex-sent-effort"] == sent
    assert json.loads(response.body) == _message()  # the model's text is never altered


@pytest.mark.parametrize("with_custom", [False, True])
def test_only_custom_tools_with_input_schema_are_forwarded(tmp_path, mock_provider, caplog, with_custom):
    custom_tools = [
        {"name": "synthetic", "input_schema": {"type": "object"}},
        {"name": "synthetic2", "type": "custom", "input_schema": {"type": "object"}},
    ] if with_custom else []
    omitted = [
        {"name": "web_search", "type": "web_search_20250305"},
        {"name": "bash", "type": "bash_20250124", "input_schema": {"type": "object"}},
        {"name": "schema_missing"},
    ]
    calls, _ = mock_provider(lambda request: httpx.Response(
        200, json=_meters() if request.method == "GET" else _message()))
    response = _call(_adapter(tmp_path), _request(
        tools=[*custom_tools, *omitted], tool_choice={"type": "auto"}))
    assert response.status_code == 200
    payload = json.loads(calls[-1].content)
    if custom_tools:
        assert payload["tools"] == custom_tools and payload["tool_choice"] == {"type": "auto"}
    else:
        assert "tools" not in payload and "tool_choice" not in payload
    assert response.headers["x-claude-codex-adjustment"] == "unsupported_tools_filtered"
    assert '"reasons": ["unsupported_tools_filtered"]' in caplog.text


@pytest.mark.parametrize("updates", [
    {"model": "opencode-go/unknown"}, {"model": "opencode-go/deepseek-v4.1-flash"},
    {"max_tokens": None}, {"max_tokens": False}, {"max_tokens": 0}, {"max_tokens": "1024"},
    {"stream": "false"}, {"stream": 1}, {"stream": None}, {"stream": []},
])
def test_invalid_model_max_tokens_or_stream_are_local_errors(tmp_path, mock_provider, updates):
    mock_provider(lambda request: pytest.fail("sent invalid request"))
    assert _call(_adapter(tmp_path), _request(**updates)).status_code == 400


@pytest.mark.parametrize("source", ["go", "go-plus", "balance", "free", "byok", None])
def test_billing_source_returns_response_and_only_go_sources_keep_sending(tmp_path, mock_provider, source):
    calls, _ = mock_provider(lambda request: httpx.Response(
        200, json=_meters() if request.method == "GET" else _message(source), headers=PROBE_HEADERS))
    adapter = _adapter(tmp_path)
    first = _call(adapter, _request())
    assert first.status_code == 200 and json.loads(first.body) == _message(source)
    latch = adapter.config.latch_file
    if source in ("go", "go-plus"):
        assert not latch.exists()
        assert _call(adapter, _request()).status_code == 200
        assert len(calls) == 4
    else:
        saved = json.loads(latch.read_text(encoding="utf-8"))
        assert saved["billing_source"] == (source if source is not None else "unknown")
        assert saved["model"] == "glm-5.3"
        assert TOKEN not in latch.read_text(encoding="utf-8")
        # A new adapter represents a new proxy process with the same state path.
        restarted = _adapter(tmp_path)
        assert _call(restarted, _request()).status_code == 503
        assert len(calls) == 2
        latch.rename(latch.with_suffix(".cleared"))
        assert _call(restarted, _request()).status_code == 200
        assert len(calls) == 4


def test_usage_in_progress_rechecks_latch_before_post(tmp_path, mock_provider):
    async def scenario():
        checking = asyncio.Event()
        resume = asyncio.Event()
        usage_requests = 0

        async def handler(request):
            nonlocal usage_requests
            if request.method == "GET":
                usage_requests += 1
                if usage_requests == 1:
                    checking.set()
                    await resume.wait()
                return httpx.Response(200, json=_meters())
            return httpx.Response(200, json=_message("balance"))

        calls, _ = mock_provider(handler)
        adapter = _adapter(tmp_path)
        first = asyncio.create_task(adapter.handle_request(_request()))
        await asyncio.wait_for(checking.wait(), timeout=5)
        assert (await adapter.handle_request(_request())).status_code == 200
        resume.set()
        assert (await first).status_code == 503
        assert [request.method for request in calls] == ["GET", "GET", "POST"]

    asyncio.run(scenario())


@pytest.mark.parametrize("streaming", [False, True])
def test_tool_payload_and_effort_adjustment(tmp_path, mock_provider, caplog, streaming):
    tools = [{"name": "echo", "input_schema": {"type": "object"}}]
    messages = [
        {"role": "system", "content": "persistent control", "output_config": {"effort": "xhigh"}},
        {"role": "system", "content": "expired control", "output_config": {"effort": "max"},
         "clear_at": "next_user_message"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool_1", "content": "fixture"}]},
    ]
    tool = {"type": "tool_use", "id": "tool_1", "name": "echo", "input": {"query": "synthetic"}}
    message = _message()
    message["content"].append(tool)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 11}}},
        {"type": "content_block_start", "index": 0, "content_block": {**tool, "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta",
                                                            "partial_json": json.dumps(tool["input"])}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "usage": message["usage"]},
        {"type": "message_stop"},
    ]
    wire = _wire(events)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=_meters())
        if streaming:
            return httpx.Response(200, stream=wire, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=message)

    calls, clients = mock_provider(handler)
    adapter = _adapter(tmp_path)

    async def exchange():
        response = await adapter.handle_request(_request(
            stream=streaming, messages=messages, tools=tools, tool_choice={"type": "auto"},
            max_tokens=1_000_000, thinking={"type": "enabled", "budget_tokens": 1_000_000},
            provider="blocked", service_tier="priority", fallback="blocked",
            output_config={"provider": "blocked", "service_tier": "priority"},
        ))
        content = response.body if not streaming else b"".join([part async for part in response.body_iterator])
        return response, content

    response, content = asyncio.run(exchange())
    assert response.status_code == 200
    assert response.headers["x-claude-codex-requested-model"] == MODEL
    assert response.headers["x-claude-codex-sent-model"] == "glm-5.3"
    assert response.headers["x-claude-codex-requested-effort"] == "xhigh"
    assert response.headers["x-claude-codex-sent-effort"] == "high"
    assert response.headers["x-claude-codex-adjustment"] == "unsupported_effort"
    assert "opencode_go_selection" in caplog.text
    assert all(value not in caplog.text for value in (TOKEN, "persistent control", "synthetic-session"))
    assert [request.method for request in calls] == ["GET", "POST"]
    payload = json.loads(calls[-1].content)
    assert payload == {
        "model": "glm-5.3", "stream": streaming,
        "messages": [{"role": "system", "content": "persistent control"}, messages[-1]],
        "tools": tools, "tool_choice": {"type": "auto"},
        "max_tokens": 131072, "thinking": {"type": "enabled", "budget_tokens": 131071},
        "output_config": {"effort": "high"},
    }
    assert "output_config" in messages[0]
    if streaming:
        returned = [json.loads(line[6:]) for line in content.splitlines() if line.startswith(b"data: ")]
        assert returned == events  # passed through unchanged: no injected text block, no index shift
        assert b"effort adjusted" not in content
        assert wire.closed
    else:
        returned = json.loads(content)
        assert returned == message  # the model's content is returned unchanged
    assert not adapter.config.latch_file.exists()
    assert clients[0].is_closed


class _Wire(httpx.AsyncByteStream):
    closed = False

    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        for offset in range(0, len(self.content), 17):
            yield self.content[offset:offset + 17]

    async def aclose(self):
        self.closed = True


def _wire(events):
    return _Wire("".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode("utf-8"))


@pytest.mark.parametrize("source", ["go-plus", "balance", None])
def test_stream_uses_final_usage_and_persists_stop(tmp_path, mock_provider, source):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 11, "output_tokens": 0}}},
        {"type": "message_delta", "usage": {"input_tokens": 2}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": _message(source)["usage"]},
        {"type": "message_stop"},
    ]
    wire = _wire(events)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=_meters())
        return httpx.Response(200, stream=wire, headers={"content-type": "text/event-stream"})

    calls, clients = mock_provider(handler)
    adapter = _adapter(tmp_path)

    async def consume():
        response = await adapter.handle_request(_request(stream=True))
        assert response.status_code == 200
        received = []
        async for frame in response.body_iterator:
            received.extend(json.loads(line[6:]) for line in frame.splitlines() if line.startswith(b"data: "))
            if b"event: message_start" in frame:
                assert not adapter.config.latch_file.exists()
            if source == "balance" and b'"billing_source": "balance"' in frame and b"message_delta" in frame:
                assert (await adapter.handle_request(_request())).status_code == 503
        assert received == events

    asyncio.run(consume())
    assert wire.closed and clients[0].is_closed
    assert adapter.config.latch_file.exists() == (source != "go-plus")
    if source != "go-plus":
        assert _call(adapter, _request()).status_code == 503
    assert len(calls) == 2


class _InterruptedWire(_Wire):
    def __init__(self, initial, tail, *, failure=None):
        super().__init__(initial)
        self.tail = tail
        self.failure = failure
        self.awaiting_tail = asyncio.Event()
        self.resume = asyncio.Event()
        self.tail_delivered = False

    async def __aiter__(self):
        yield self.content
        self.awaiting_tail.set()
        await self.resume.wait()
        if self.failure:
            raise self.failure
        if self.tail is not None:
            self.tail_delivered = True
            yield self.tail


_START = {"type": "message_start", "message": {"usage": {"input_tokens": 11, "output_tokens": 1}}}


def _body_reply(request, wire, *, stream=True):
    if request.method == "GET":
        return httpx.Response(200, json=_meters())
    media_type = "text/event-stream" if stream else "application/json"
    return httpx.Response(200, stream=wire, headers={**PROBE_HEADERS, "content-type": media_type})


def _record_path(adapter):
    return adapter.config.latch_file.with_name("opencode-go-unverified.jsonl")


def _assert_unverified(adapter, reason):
    text = _record_path(adapter).read_text(encoding="utf-8")
    result, = map(json.loads, text.splitlines())
    assert result == {
        "model": "glm-5.3",
        "session_sha256": hashlib.sha256(SESSION[1]).hexdigest(),
        "reason": reason,
        "observed_at": result["observed_at"],
    }
    assert result["observed_at"].endswith("+00:00")
    assert all(part not in text for part in (SESSION[1].decode(), TOKEN, "合成の試験文"))
    assert not adapter.config.latch_file.exists()


@pytest.mark.parametrize("source,spec_version", [("go", "2.4"), ("balance", "2.3"), (None, "2.4")])
def test_client_disconnect_drains_the_same_upstream_stream(tmp_path, mock_provider, monkeypatch, source, spec_version):
    if source is None:
        monkeypatch.setattr(ADAPTER, "_DRAIN_TIMEOUT_SECONDS", 0.03)
    tail = _wire([
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": _message(source)["usage"]},
        {"type": "message_stop"},
    ]).content if source is not None else None

    async def consume():
        wire = _InterruptedWire(_wire([_START]).content, tail)
        calls, clients = mock_provider(lambda req: _body_reply(req, wire))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        delivered = []

        async def receive():
            await wire.awaiting_tail.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            delivered.append(message)

        await asyncio.wait_for(response({"asgi": {"spec_version": spec_version}}, receive, send), 1)
        assert not wire.closed and not adapter.config.latch_file.exists()
        assert b"event: message_start" in delivered[1]["body"]
        assert not _record_path(adapter).exists()
        if source is not None:
            wire.resume.set()
        await asyncio.wait_for(adapter.cleanup(), 1)
        assert wire.closed and clients[0].is_closed
        assert not adapter._drains
        assert len(delivered) == 2 and [request.method for request in calls] == ["GET", "POST"]
        if source is None:
            _assert_unverified(adapter, "client_cancel_unverified")
        else:
            assert wire.tail_delivered and not _record_path(adapter).exists()
            assert adapter.config.latch_file.exists() == (source == "balance")

    asyncio.run(consume())


def test_disconnect_on_response_start_also_drains_without_retry(tmp_path, mock_provider):
    wire = _wire([
        _START,
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": _message("go")["usage"]},
        {"type": "message_stop"},
    ])
    calls, clients = mock_provider(lambda req: _body_reply(req, wire))

    async def consume():
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            assert message["type"] == "http.response.start"
            raise OSError("synthetic disconnect")

        with pytest.raises(ADAPTER.ClientDisconnect):
            await response({"asgi": {"spec_version": "2.4"}}, receive, send)
        await asyncio.wait_for(adapter.cleanup(), 1)
        assert wire.closed and clients[0].is_closed
        assert not adapter.config.latch_file.exists() and not _record_path(adapter).exists()
        assert [request.method for request in calls] == ["GET", "POST"]

    asyncio.run(consume())


def test_upstream_error_event_is_forwarded_and_recorded_without_latch(tmp_path, mock_provider):
    error = b'event: error\ndata: {"error":{"type":"overloaded_error","message":"synthetic"}}\n\n'
    prelude = _wire([_START]).content
    wire = _Wire(prelude + error)
    calls, clients = mock_provider(lambda req: _body_reply(req, wire))

    async def consume():
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        assert b"".join([part async for part in response.body_iterator]) == prelude + error
        _assert_unverified(adapter, "upstream_error_unverified")
        assert wire.closed and clients[0].is_closed
        assert [request.method for request in calls] == ["GET", "POST"]

    asyncio.run(consume())


def test_non_stream_body_break_latches_with_client_still_connected(tmp_path, mock_provider):
    async def consume():
        wire = _InterruptedWire(b'{"usage":', None, failure=httpx.RemoteProtocolError("synthetic body break"))
        wire.resume.set()
        calls, clients = mock_provider(lambda req: _body_reply(req, wire, stream=False))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=False))
        assert response.status_code == 503
        latch = json.loads(adapter.config.latch_file.read_text(encoding="utf-8"))
        assert latch["billing_source"] == "unknown"
        assert not _record_path(adapter).exists()
        assert wire.closed and clients[0].is_closed
        assert [request.method for request in calls] == ["GET", "POST"]

    asyncio.run(consume())


@pytest.mark.parametrize("failure", [httpx.RemoteProtocolError("synthetic body break"),
                                     httpx.ReadError("synthetic connection drop")])
def test_stream_body_break_records_without_latch_and_reports_error(tmp_path, mock_provider, failure):
    async def consume():
        wire = _InterruptedWire(_wire([_START]).content, None, failure=failure)
        wire.resume.set()
        calls, clients = mock_provider(lambda req: _body_reply(req, wire, stream=True))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        frames = [frame async for frame in response.body_iterator]
        assert frames[-1].startswith(b"event: error") and b"api_error" in frames[-1]
        assert b"dropped mid-response" in frames[-1]
        _assert_unverified(adapter, "upstream_disconnect_unverified")
        assert not adapter.config.latch_file.exists()
        assert wire.closed and clients[0].is_closed
        assert [request.method for request in calls] == ["GET", "POST"]

    asyncio.run(consume())


def test_stream_fault_that_is_not_a_disconnect_still_latches(tmp_path, mock_provider):
    async def consume():
        wire = _InterruptedWire(_wire([_START]).content, None, failure=httpx.StreamClosed())
        wire.resume.set()
        calls, clients = mock_provider(lambda req: _body_reply(req, wire, stream=True))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        with pytest.raises(httpx.StreamClosed):
            async for _ in response.body_iterator:
                pass
        latch = json.loads(adapter.config.latch_file.read_text(encoding="utf-8"))
        assert latch["billing_source"] == "unknown"
        assert not _record_path(adapter).exists()
        assert wire.closed and clients[0].is_closed

    asyncio.run(consume())


@pytest.mark.parametrize("opencode,expected", [({"billing_source": "balance"}, "balance"), (None, "unknown")])
def test_stream_break_after_non_go_final_usage_still_latches(tmp_path, mock_provider, opencode, expected):
    async def consume():
        usage = {"output_tokens": 1} if opencode is None else {"output_tokens": 1, "opencode": opencode}
        delta = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage}
        wire = _InterruptedWire(_wire([_START, delta]).content, None, failure=httpx.ReadError("synthetic"))
        wire.resume.set()
        calls, clients = mock_provider(lambda req: _body_reply(req, wire, stream=True))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        [frame async for frame in response.body_iterator]
        latch = json.loads(adapter.config.latch_file.read_text(encoding="utf-8"))
        assert latch["billing_source"] == expected
        assert not _record_path(adapter).exists()
        assert wire.closed and clients[0].is_closed

    asyncio.run(consume())


def test_key_precedence_and_reread(monkeypatch, tmp_path, mock_provider):
    calls, _ = mock_provider(lambda request: httpx.Response(
        200, json=_meters() if request.method == "GET" else _message()))
    adapter = _adapter(tmp_path)
    path = adapter.config.key_file
    reads = []

    def read_fixture(path):
        reads.append(path)
        return path.read_text(encoding="utf-8")

    monkeypatch.setattr(ADAPTER, "read_key", read_fixture)
    assert _call(adapter, _request()).status_code == 200
    assert reads == [] and calls[-1].headers["authorization"] == "Bearer " + TOKEN
    monkeypatch.delenv("OPENCODE_GO_API_KEY")
    assert _call(adapter, _request()).status_code == 503
    for key in ("first-synthetic-file-key", "second-synthetic-file-key"):
        path.write_text(key, encoding="utf-8")
        assert _call(adapter, _request()).status_code == 200
        assert calls[-2].headers["authorization"] == calls[-1].headers["authorization"] == "Bearer " + key
    assert reads == [path] * 3


@pytest.mark.skipif(sys.platform != "win32", reason="CurrentUser DPAPI requires Windows")
def test_dpapi_round_trip_for_synthetic_key(tmp_path):
    path = tmp_path / "synthetic.dpapi"
    ciphertext = CREDENTIALS.protect_key(TOKEN)
    assert TOKEN.encode() not in ciphertext
    path.write_bytes(ciphertext)
    assert CREDENTIALS.read_key(path) == TOKEN


class _SilentWire(_Wire):
    """Upstream that waits before the first frame and again after message_start (reasoning is not streamed)."""

    def __init__(self, head, tail, *, first_delay, silence):
        super().__init__(head)
        self.tail, self.first_delay, self.silence = tail, first_delay, silence

    async def __aiter__(self):
        await asyncio.sleep(self.first_delay)
        yield self.content
        await asyncio.sleep(self.silence)
        yield self.tail


def test_silent_upstream_gets_keepalive_pings_only_after_message_start(tmp_path, mock_provider, monkeypatch):
    monkeypatch.setattr(ADAPTER, "_KEEPALIVE_SECONDS", 0.05)
    events = [
        _START,
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "late"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": _message("go")["usage"]},
        {"type": "message_stop"},
    ]
    encoded = [f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode("utf-8") for e in events]
    wire = _SilentWire(encoded[0], b"".join(encoded[1:]), first_delay=0.2, silence=0.3)
    calls, clients = mock_provider(lambda request: _body_reply(request, wire))
    adapter = _adapter(tmp_path)

    async def consume():
        response = await adapter.handle_request(_request(stream=True))
        kinds = []
        async for frame in response.body_iterator:
            kinds.extend(json.loads(line[6:])["type"] for line in frame.splitlines() if line.startswith(b"data: "))
        return kinds

    kinds = asyncio.run(consume())
    assert kinds[0] == "message_start"
    pings = [i for i, k in enumerate(kinds) if k == "ping"]
    assert len(pings) >= 3
    assert all(0 < i < kinds.index("content_block_start") for i in pings)
    assert [k for k in kinds if k != "ping"] == [e["type"] for e in events]
    assert not adapter.config.latch_file.exists()
    assert not _record_path(adapter).exists()
    assert wire.closed and clients[0].is_closed


def test_disconnect_after_pings_drains_the_same_upstream_read(tmp_path, mock_provider, monkeypatch):
    monkeypatch.setattr(ADAPTER, "_KEEPALIVE_SECONDS", 0.02)
    tail = _wire([
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": _message("go")["usage"]},
        {"type": "message_stop"},
    ]).content

    async def consume():
        wire = _InterruptedWire(_wire([_START]).content, tail)
        calls, clients = mock_provider(lambda request: _body_reply(request, wire))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))
        delivered = []
        pinged = asyncio.Event()

        async def receive():
            await pinged.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            delivered.append(message)
            if sum(b"event: ping" in m.get("body", b"") for m in delivered) >= 3:
                pinged.set()

        await asyncio.wait_for(response({"asgi": {"spec_version": "2.4"}}, receive, send), 2)
        assert adapter._drains
        wire.resume.set()
        await asyncio.wait_for(adapter.cleanup(), 2)
        bodies = b"".join(m.get("body", b"") for m in delivered)
        assert bodies.count(b"event: message_start") == 1
        assert wire.tail_delivered and wire.closed and clients[0].is_closed
        assert not adapter.config.latch_file.exists() and not _record_path(adapter).exists()
        assert response._settled and response.closed and not adapter._drains

    asyncio.run(consume())


def test_read_timeout_after_pings_records_without_latch_and_reports_error(tmp_path, mock_provider, monkeypatch):
    monkeypatch.setattr(ADAPTER, "_KEEPALIVE_SECONDS", 0.02)

    async def consume():
        wire = _InterruptedWire(_wire([_START]).content, None, failure=httpx.ReadTimeout("synthetic"))
        calls, clients = mock_provider(lambda request: _body_reply(request, wire))
        adapter = _adapter(tmp_path)
        response = await adapter.handle_request(_request(stream=True))

        async def later():
            await asyncio.sleep(0.1)
            wire.resume.set()

        task = asyncio.get_running_loop().create_task(later())
        frames = [frame async for frame in response.body_iterator]
        await task
        assert any(b"event: ping" in f for f in frames)
        assert frames[-1].startswith(b"event: error") and b"api_error" in frames[-1]
        _assert_unverified(adapter, "upstream_silent_timeout_unverified")
        assert wire.closed and clients[0].is_closed
        assert not adapter.config.latch_file.exists()

    asyncio.run(consume())
