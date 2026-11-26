from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from ccproxy.models.provider import ModelCard

from .protocol import MODEL_PREFIX


def _models_config() -> dict:
    paths = (
        Path(__file__).resolve().parents[2] / "models.json",
        Path.home() / ".claude-codex" / "config" / "models.json",
    )
    for path in paths:
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(config["backends"]["opencodego"], dict):
                return config
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return {}


def _model_profile(config: dict) -> dict:
    return config.get("backends", {}).get("opencodego", {})


def _default_models() -> list[ModelCard]:
    config = _models_config()
    models = _model_profile(config).get("availableModels", [])
    labels = {option["model"]: option["label"] for option in config.get("modelPicker", {}).get("options", [])}
    cards = []
    for model in models:
        if isinstance(model, str) and model.startswith(MODEL_PREFIX):
            model_id = model.removeprefix(MODEL_PREFIX)
            cards.append(ModelCard(id=model_id, owned_by="opencodego", root=model_id,
                                   display_name=labels.get(model, f"OpenCode Go · {model_id}")))
    return cards


class ModelLimits(BaseModel):

    max_output_tokens: int = Field(alias="maxOutputTokens", gt=0)
    efforts: list[str]


class OpenCodeGoSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OPENCODE_GO_", extra="ignore")

    timeout_seconds: float = Field(default=600.0, gt=0)
    models_endpoint: list[ModelCard] = Field(default_factory=_default_models)
    model_limits: dict[str, ModelLimits] = Field(default_factory=lambda: _model_profile(_models_config()).get("modelLimits", {}))

    @property
    def key_file(self) -> Path:
        return Path.home() / ".claude-codex" / "keys" / "opencode-go.dpapi"

    @property
    def latch_file(self) -> Path:
        return Path.home() / ".claude-codex" / "state" / "opencode-go-billing-latch.json"
