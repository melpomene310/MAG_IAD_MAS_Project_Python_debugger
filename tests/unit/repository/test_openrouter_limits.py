"""Price-limited DeepSeek runs use the configured route and conservative rates."""

import pytest

from debugmas.config import CONFIGS_DIR, Settings, load_experiment_config, resolve_llm
from debugmas.experiment.repo_runner import _apply_openrouter_limits, _make_model

CONFIG = CONFIGS_DIR / "repo" / "deepseek_small.yaml"


def test_resolved_caps_are_enforced_in_request_and_budget():
    cfg = load_experiment_config(CONFIG)
    settings = Settings(
        _env_file=None,
        openai_base_url="https://openrouter.ai/api/v1",
        openai_api_key="test-key",
        price_input_per_1m=0.13,
        price_output_per_1m=0.52,
    )
    resolved = resolve_llm(cfg, settings)
    _apply_openrouter_limits(cfg, resolved)
    client = _make_model(resolved, settings)
    body = client._params()["extra_body"]
    assert body["provider"] == {
        "order": ["sail-research/fp4"],
        "allow_fallbacks": False,
        "require_parameters": True,
        "max_price": {"prompt": 0.075, "completion": 0.30, "request": 0},
    }
    assert body["reasoning"] == {"enabled": False}
    assert [resolved[f"price_{kind}_per_1m"] for kind in ("input", "cached_input", "output")] == [
        0.075,
        0.075,
        0.30,
    ]


@pytest.mark.parametrize(
    "endpoint", ["http://openrouter.ai/api/v1", "https://local-proxy.example/v1"]
)
def test_price_limited_config_refuses_endpoints_that_cannot_enforce_caps(endpoint):
    cfg = load_experiment_config(CONFIG)
    with pytest.raises(ValueError, match="requires https://openrouter.ai/api/v1"):
        _apply_openrouter_limits(cfg, {"base_url": endpoint})
