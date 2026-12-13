"""Verify an installed Ollama model before using the free dev backend."""

from __future__ import annotations

import json
from typing import Any
from urllib.request import Request, urlopen

from debugmas.llm.client import LLMClient

OLLAMA = "http://host.docker.internal:11434"


def _metadata(path: str, payload: dict[str, str] | None = None) -> dict:
    request = Request(
        OLLAMA + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=8) as response:
        return json.load(response)


def local_client(name: str, resolved: dict[str, Any]) -> tuple[LLMClient, str]:
    installed = next(
        (model for model in _metadata("/api/tags").get("models", []) if model.get("name") == name),
        None,
    )
    if not installed or not installed.get("size") or not installed.get("digest"):
        raise ValueError(f"Ollama model '{name}' must be installed locally.")
    details = _metadata("/api/show", {"model": name})
    if (
        details.get("remote_host")
        or details.get("remote_model")
        or name.endswith(("-cloud", ":cloud"))
    ):
        raise ValueError("Cloud-backed Ollama models are unavailable in local mode.")
    if "tools" not in details.get("capabilities", []):
        raise ValueError(f"Ollama model '{name}' must support tool calls.")
    return (
        LLMClient(
            model=name,
            base_url=OLLAMA + "/v1",
            api_key="ollama",
            temperature=resolved["temperature"],
            timeout_s=resolved["timeout_s"],
            max_output_tokens=resolved["max_output_tokens"],
            max_retries=0,
            extra_body={"reasoning_effort": "none"}
            if "thinking" in details["capabilities"]
            else None,
        ),
        installed["digest"],
    )
