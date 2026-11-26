"""Exercise the dispatcher and ccproxy request pipeline with a synthetic sender."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request, Response

from ccproxy.core.logging import configure_structlog
from ccproxy.plugins.codex.adapter import CodexAdapter
from ccproxy.plugins.codex.bridge_metadata import metadata_record
from ccproxy.plugins.codex.config import CodexSettings
from ccproxy.services.adapters.format_registry import FormatRegistry
from ccproxy.services.adapters.simple_converters import register_converters
from ccproxy.utils.model_mapper import ModelMapper


ROOT = Path(__file__).resolve().parents[2]
DISPATCHER = ROOT / "runtime/ccproxy-plugins/dispatcher/routes.py"
CONFIG = ROOT / "runtime/claude-codex-proxy/config.toml"
GPT62 = ("gpt-6.2-sol", "gpt-6.2-astra")
LEGACY = ("gpt-6.1-sol", "gpt-6-astra")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")


@pytest.fixture(scope="module")
def dispatcher():
    configure_structlog()
    spec = importlib.util.spec_from_file_location("gpt62_dispatcher", DISPATCHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("model", [*GPT62, *LEGACY])
def test_default_codex_registry_has_exact_routes(model):
    settings = CodexSettings()
    assert model in {card.id for card in settings.models_endpoint}
    match = ModelMapper(settings.model_mappings).map(model)
    assert match.mapped == model
    assert match.rule is not None and match.rule.kind == "exact"


@pytest.mark.parametrize("picker_id", [False, True], ids=["model-id", "gateway-id"])
@pytest.mark.parametrize("model,effort", [
    *((model, effort) for model in GPT62 for effort in EFFORTS),
    *((model, "max") for model in LEGACY),
])
def test_router_preserves_model_and_effort_in_codex_payload(dispatcher, picker_id, model, effort):
    plugin_config = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["plugins"]["codex"]
    settings = CodexSettings.model_validate({**plugin_config, "base_url": "https://codex.invalid"})
    assert model in {card.id for card in settings.models_endpoint}
    match = ModelMapper(settings.model_mappings).map(model)
    assert match.mapped == model
    assert match.rule is not None and match.rule.kind == "exact"

    formats = FormatRegistry()
    register_converters(formats)
    send = AsyncMock(return_value=Response(status_code=200))
    adapter = CodexAdapter(
        detection_service=None, config=settings, auth_manager=None,
        http_pool_manager=SimpleNamespace(get_client=AsyncMock(return_value=None)),
        streaming_handler=SimpleNamespace(handle_streaming_request=send),
        format_registry=formats,
    )
    adapter.prepare_provider_headers = AsyncMock(return_value={"session-id": "synthetic"})

    def get_runtime(backend):
        assert backend == "codex"
        return SimpleNamespace(adapter=adapter)

    app = SimpleNamespace(state=SimpleNamespace(plugin_registry=SimpleNamespace(get_runtime=get_runtime)))
    requested = f"anthropic/gateway/codex/{model}" if picker_id else model
    raw = json.dumps({
        "model": requested, "max_tokens": 100, "stream": True,
        "system": "Synthetic request.",
        "messages": [{"role": "user", "content": "Return fixture answer."}],
        "output_config": {"effort": effort},
    }).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "path": "/router/v1/messages",
        "app": app, "headers": [(b"content-type", b"application/json")],
    }, receive)
    response = asyncio.run(dispatcher.dispatch_messages(request, auth=None))

    assert response.status_code == 200
    assert response.headers["x-claude-codex-requested-model"] == requested
    assert response.headers["x-claude-codex-routed-model"] == model
    assert response.headers["x-claude-codex-backend"] == "codex"
    send.assert_awaited_once()
    sent = send.await_args.kwargs
    assert sent["url"] == "https://codex.invalid/responses"
    payload = json.loads(sent["body"])
    assert payload["model"] == model
    assert payload["reasoning"]["effort"] == effort
    assert metadata_record("request", "synthetic", payload)["effort"] == effort
    assert "service_tier" not in payload
