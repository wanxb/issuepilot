"""4.x: DISABLE_ANTHROPIC_PRIMARY kill-switch 单测。

中转代理账号池失效时打开此开关，让 factory 把 fallback (DeepSeek) 提升为
primary，跳过整条 anthropic chain。
"""
from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _clear_factory_cache() -> None:
    from app.core.config import get_settings
    from app.llm.factory import clear_cache
    clear_cache()
    get_settings.cache_clear()  # type: ignore[attr-defined]
    yield
    clear_cache()
    get_settings.cache_clear()  # type: ignore[attr-defined]


def _fake_yaml(agents: dict[str, Any]) -> dict[str, Any]:
    return {"agents": agents}


def _make_anthropic_agent_with_fallback() -> dict[str, Any]:
    return {
        "agent_a": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
            "model_fallbacks": ["claude-opus-4-7"],
            "fallback": {
                "enabled": True,
                "provider": "deepseek",
                "model": "DeepSeek-V4-Pro",
                "base_url": "https://api.deepseek.com/anthropic",
                "auth_token_env": "DEEPSEEK_ANTHROPIC_TOKEN",
            },
        }
    }


def test_kill_switch_off_uses_anthropic_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关关（默认）→ 正常构造 primary chain + fallback。"""
    import app.llm.anthropic_client as ac
    import app.llm.factory as factory

    captured: list[dict[str, Any]] = []

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.append(kw)
        async def close(self) -> None: ...

    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)
    monkeypatch.setenv("DEEPSEEK_ANTHROPIC_TOKEN", "deepseek-tok")
    monkeypatch.setenv("DISABLE_ANTHROPIC_PRIMARY", "false")
    monkeypatch.setattr(factory, "_load_yaml", lambda: _fake_yaml(_make_anthropic_agent_with_fallback()))

    fb = factory.build_client("agent_a")
    # chain 长 2（sonnet + opus），还有 1 个 deepseek fallback = 3 个 SDK client
    assert len(fb.primary_chain) == 2
    assert fb.fallback is not None
    assert fb.primary_chain[0].provider == "anthropic"
    assert fb.fallback.provider == "deepseek"


def test_kill_switch_on_promotes_fallback_to_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开关开 → 跳过 anthropic chain，DeepSeek 直接做 primary。"""
    import app.llm.anthropic_client as ac
    import app.llm.factory as factory

    captured_models: list[str] = []
    captured_base_urls: list[str | None] = []

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured_base_urls.append(kw.get("base_url"))
        async def close(self) -> None: ...

    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)
    monkeypatch.setenv("DEEPSEEK_ANTHROPIC_TOKEN", "deepseek-tok")
    monkeypatch.setenv("DISABLE_ANTHROPIC_PRIMARY", "true")
    monkeypatch.setattr(factory, "_load_yaml", lambda: _fake_yaml(_make_anthropic_agent_with_fallback()))

    fb = factory.build_client("agent_a")

    # chain 只有 1 个 client（升级后的 DeepSeek），无 fallback 兜底
    assert len(fb.primary_chain) == 1
    assert fb.fallback is None
    assert fb.primary_chain[0].provider == "deepseek"
    assert fb.primary_chain[0].model == "DeepSeek-V4-Pro"
    # 升级后的 client 应该用 DeepSeek base_url，而不是 ANTHROPIC_BASE_URL
    assert any("deepseek.com" in (u or "") for u in captured_base_urls)


def test_kill_switch_on_without_fallback_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开关开但没配 fallback → 报清晰错误，不静默回退到 anthropic。"""
    import app.llm.factory as factory

    monkeypatch.setenv("DISABLE_ANTHROPIC_PRIMARY", "true")
    no_fallback = {
        "agent_a": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
            "fallback": {"enabled": False},
        }
    }
    monkeypatch.setattr(factory, "_load_yaml", lambda: _fake_yaml(no_fallback))

    with pytest.raises(factory.ModelsYamlError, match="no .*enabled fallback"):
        factory.build_client("agent_a")


def test_kill_switch_on_non_anthropic_agent_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开关只对 anthropic primary 生效；OpenAI 之类的 provider 不受影响。"""
    import app.llm.factory as factory

    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setenv("DISABLE_ANTHROPIC_PRIMARY", "true")
    openai_agent = {
        "agent_a": {
            "provider": "openai",
            "model": "gpt-4o",
            "api_key_env": "OPENAI_API_KEY",
        }
    }
    monkeypatch.setattr(factory, "_load_yaml", lambda: _fake_yaml(openai_agent))

    fb = factory.build_client("agent_a")
    assert len(fb.primary_chain) == 1
    assert fb.primary_chain[0].provider == "openai"
