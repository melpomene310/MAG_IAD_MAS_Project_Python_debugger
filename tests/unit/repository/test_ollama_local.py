"""Local dev runs accept installed tool models and refuse cloud-backed models."""

import pytest

from debugmas.llm import ollama_local

OPTIONS = {"temperature": 0.0, "timeout_s": 30, "max_output_tokens": 1024}


def test_local_model_is_pinned_and_configured_without_provider_credentials(monkeypatch):
    def metadata(path, _payload=None):
        if path == "/api/tags":
            return {"models": [{"name": "local:8b", "size": 1000, "digest": "abc"}]}
        return {"capabilities": ["completion", "tools", "thinking"]}

    monkeypatch.setattr(ollama_local, "_metadata", metadata)
    client, digest = ollama_local.local_client("local:8b", OPTIONS)
    assert digest == "abc"
    assert client.base_url == "http://host.docker.internal:11434/v1"
    assert client._params()["extra_body"] == {"reasoning_effort": "none"}


def test_local_mode_rejects_cloud_aliases(monkeypatch):
    def metadata(path, _payload=None):
        if path == "/api/tags":
            return {"models": [{"name": "proxy", "size": 1000, "digest": "abc"}]}
        return {"remote_host": "example.invalid", "capabilities": ["tools"]}

    monkeypatch.setattr(ollama_local, "_metadata", metadata)
    with pytest.raises(ValueError, match="Cloud-backed"):
        ollama_local.local_client("proxy", OPTIONS)
