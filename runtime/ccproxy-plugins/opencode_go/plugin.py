from __future__ import annotations

from ccproxy.core.plugins import BaseProviderPluginFactory, ProviderPluginRuntime

from .adapter import OpenCodeGoAdapter
from .config import OpenCodeGoSettings


class OpenCodeGoRuntime(ProviderPluginRuntime):
    async def _on_initialize(self) -> None:
        if not self.context:
            raise RuntimeError("Context not set")
        await super()._on_initialize()
        try:
            self.config = self.context.get(OpenCodeGoSettings)
        except ValueError:
            self.config = OpenCodeGoSettings()


class OpenCodeGoFactory(BaseProviderPluginFactory):
    cli_safe = False
    plugin_name = "opencodego"
    plugin_description = "OpenCode Go Anthropic Messages gateway"
    runtime_class = OpenCodeGoRuntime
    adapter_class = OpenCodeGoAdapter
    config_class = OpenCodeGoSettings
    detection_service_class = None
    credentials_manager_class = None
    auth_manager_name = None
    routers = []
    dependencies = []
    optional_requires = []


factory = OpenCodeGoFactory()
