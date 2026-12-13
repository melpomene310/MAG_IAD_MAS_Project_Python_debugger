"""Price-limited DeepSeek runs use the configured route and conservative rates."""

import pytest

from debugmas.config import CONFIGS_DIR, Settings, load_experiment_config, resolve_llm
from debugmas.experiment.repo_runner import (
    MATRIX,
    _apply_openrouter_limits,
    _make_model,
    _solver_config,
)

CONFIG = CONFIGS_DIR / "repo" / "deepseek_small.yaml"


def test_all_final_solvers_keep_the_same_frozen_model_and_budgets():
    base = load_experiment_config(CONFIGS_DIR / "repo" / "experiment.yaml")
    settings = Settings(_env_file=None, openai_api_key="test-key")
    expected = resolve_llm(base, settings)
    for name in MATRIX:
        cfg = _solver_config(base, name)
        resolved = resolve_llm(cfg, settings)
        _apply_openrouter_limits(cfg, resolved)
        assert resolved == expected
        assert (cfg.max_steps, cfg.max_tokens_per_task, cfg.task_timeout_s) == (30, 300_000, 1800)
        assert cfg.repository_study == base.repository_study
    body = _make_model(expected, settings)._params()["extra_body"]
    assert body["provider"]["only"] == ["deepinfra/fp8"]
    assert body["provider"]["allow_fallbacks"] is False
    assert body["reasoning"] == {"enabled": False}
    assert expected["price_cached_input_per_1m"] == 0.00294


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
