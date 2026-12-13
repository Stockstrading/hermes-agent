"""Provider-switch behaviour of the flat Config-page Model field (issue #14058)."""

import pytest


class TestDenormalizeProviderSwitch:
    """The flat Config-page Model field carries no provider info. When the
    model string changes to one served by a different provider, the saved
    provider must follow it (issue #14058)."""

    @pytest.fixture(autouse=True)
    def _offline_openrouter_listing(self, monkeypatch):
        """Pin the OpenRouter /models listing. The provider switch validates the model against
        it; the live listing drops models over time (``google/gemini-2.5-flash`` is gone), which
        made these tests depend on the network and on OpenRouter's current catalog."""
        monkeypatch.setattr(
            "hermes_cli.models.fetch_api_models",
            lambda *_a, **_kw: ["google/gemini-2.5-flash", "openai/gpt-5.5-zzz"],
        )

    def test_vendor_slug_switches_off_non_aggregator_provider(self):
        """ollama-local + a vendor/model slug → switch to openrouter and drop
        the stale local base_url (the issue's exact repro)."""
        from hermes_cli.web_server_config import _denormalize_config_from_web
        from unittest.mock import patch as _patch
        from hermes_cli.config import save_config

        save_config({
            "model": {
                "default": "llama3.2",
                "provider": "ollama-local",
                "base_url": "http://localhost:11434/v1",
                "api_mode": "chat_completions",
            }
        })

        with _patch("hermes_cli.models_detect.provider_has_credentials", lambda p: p == "openrouter"):
            result = _denormalize_config_from_web({"model": "google/gemini-2.5-flash"})
        model = result["model"]
        assert model["provider"] == "openrouter"
        assert model["default"] == "google/gemini-2.5-flash"
        # The old ollama-local endpoint must not carry over to openrouter (the switch resolves
        # the aggregator's own endpoint instead of leaving the field blank or stale).
        assert model.get("base_url") != "http://localhost:11434/v1"


    def test_context_length_override_survives_provider_switch(self):
        """An explicit context-length override must persist alongside a
        provider switch."""
        from hermes_cli.web_server_config import _denormalize_config_from_web
        from unittest.mock import patch as _patch
        from hermes_cli.config import save_config

        save_config({"model": {"default": "llama3.2", "provider": "ollama-local"}})

        with _patch("hermes_cli.models_detect.provider_has_credentials", lambda p: p == "openrouter"):
            result = _denormalize_config_from_web({
                "model": "google/gemini-2.5-flash",
                "model_context_length": 128000,
            })
        model = result["model"]
        assert model["provider"] == "openrouter"
        assert model["context_length"] == 128000

    def test_rejected_switch_is_400_and_leaves_the_model_block_byte_identical(self, monkeypatch):
        """``switch_model`` rejecting the inferred provider must surface as 400 from
        ``PUT /api/config`` — not fall back to the flat string, which the deep-merge would
        write OVER the on-disk ``model:`` dict (provider/base_url/api_mode/slots destroyed)."""
        from starlette.testclient import TestClient
        from hermes_constants import get_hermes_home
        from hermes_cli.model_switch import ModelSwitchResult
        from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

        cfg_path = get_hermes_home() / "config.yaml"
        cfg_path.write_text(
            "model:\n"
            "  default: llama3.2\n"
            "  provider: ollama-local\n"
            "  base_url: http://localhost:11434/v1\n"
            "  api_mode: chat_completions\n"
            "  context_length: 32000\n"
            "  model_slots:\n"
            "    fast: qwen3\n",
            encoding="utf-8")
        before = cfg_path.read_bytes()
        monkeypatch.setattr("hermes_cli.models_detect.provider_has_credentials", lambda p: p == "openrouter")
        monkeypatch.setattr("hermes_cli.model_switch.switch_model",
                            lambda **_kw: ModelSwitchResult(success=False, error_message="models.dev offline"))

        client = TestClient(app)
        client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
        resp = client.put("/api/config", json={"config": {"model": "openai/gpt-5.5-zzz"}})

        assert resp.status_code == 400 and "models.dev offline" in resp.json()["detail"]
        assert cfg_path.read_bytes() == before
