"""4.x: extra_headers 配置位单元测试。

不联网；只校验：
    - _resolve_extra_headers: dict 解析、${ENV} 占位符展开、错误类型
    - factory._build_client: extra_headers 从 cfg 透传到 client（mock anthropic SDK）
"""
from __future__ import annotations

import os
from typing import Any

import pytest


def test_resolve_returns_none_when_missing() -> None:
    from app.llm.factory import _resolve_extra_headers
    assert _resolve_extra_headers(None) is None


def test_resolve_returns_none_for_empty_dict() -> None:
    from app.llm.factory import _resolve_extra_headers
    # 空 dict 等价于未配置；让 client kwargs 不带 default_headers
    assert _resolve_extra_headers({}) is None


def test_resolve_plain_dict() -> None:
    from app.llm.factory import _resolve_extra_headers
    out = _resolve_extra_headers({
        "User-Agent": "claude-cli/2.1.185 (external, cli)",
        "x-app": "cli",
    })
    assert out == {
        "User-Agent": "claude-cli/2.1.185 (external, cli)",
        "x-app": "cli",
    }


def test_resolve_coerces_non_string_values() -> None:
    from app.llm.factory import _resolve_extra_headers
    # YAML 里数字/布尔不带引号时会解析为 int/bool；强转 str 保证 HTTP header 合法
    out = _resolve_extra_headers({"X-Retry-Count": 3, "X-Debug": True})
    assert out == {"X-Retry-Count": "3", "X-Debug": "True"}


def test_resolve_env_substitution_known(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.factory import _resolve_extra_headers
    monkeypatch.setenv("PROXY_CC_TOKEN", "sk-proxy-xyz")
    out = _resolve_extra_headers({"X-Proxy-Auth": "${PROXY_CC_TOKEN}"})
    assert out == {"X-Proxy-Auth": "sk-proxy-xyz"}


def test_resolve_env_substitution_partial_string(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.factory import _resolve_extra_headers
    monkeypatch.setenv("UA_VERSION", "2.1.185")
    out = _resolve_extra_headers({
        "User-Agent": "claude-cli/${UA_VERSION} (external, cli)",
    })
    assert out == {"User-Agent": "claude-cli/2.1.185 (external, cli)"}


def test_resolve_env_substitution_unknown_var_kept_verbatim() -> None:
    from app.llm.factory import _resolve_extra_headers
    os.environ.pop("DEFINITELY_NOT_SET_XYZ", None)
    out = _resolve_extra_headers({"X-Foo": "${DEFINITELY_NOT_SET_XYZ}"})
    # 未设的占位符保持原样；不静默替换成空串（更易排查配置错误）
    assert out == {"X-Foo": "${DEFINITELY_NOT_SET_XYZ}"}


def test_resolve_rejects_non_mapping() -> None:
    from app.llm.factory import ModelsYamlError, _resolve_extra_headers
    with pytest.raises(ModelsYamlError, match="must be a mapping"):
        _resolve_extra_headers(["User-Agent: claude-cli"])  # type: ignore[arg-type]


def test_resolve_rejects_non_string_key() -> None:
    from app.llm.factory import ModelsYamlError, _resolve_extra_headers
    with pytest.raises(ModelsYamlError, match="keys must be"):
        _resolve_extra_headers({123: "v"})  # type: ignore[dict-item]


def test_anthropic_client_passes_default_headers_to_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AnthropicClient 把 extra_headers 翻成 anthropic SDK 的 default_headers kwarg。"""
    captured: dict[str, Any] = {}

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.update(kw)

        async def close(self) -> None:
            return None

    import app.llm.anthropic_client as ac
    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)

    ac.AnthropicClient(
        model="claude-sonnet-4-6",
        api_key="dummy",
        extra_headers={"User-Agent": "claude-cli/2.1.185 (external, cli)"},
    )
    assert captured.get("default_headers") == {
        "User-Agent": "claude-cli/2.1.185 (external, cli)",
    }


def test_anthropic_client_omits_default_headers_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没配 extra_headers 时不要塞 default_headers={}，让 SDK 用自带 UA。"""
    captured: dict[str, Any] = {}

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.update(kw)

        async def close(self) -> None:
            return None

    import app.llm.anthropic_client as ac
    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)

    ac.AnthropicClient(model="claude-sonnet-4-6", api_key="dummy")
    assert "default_headers" not in captured


async def test_openai_client_merges_extra_headers() -> None:
    from app.llm.openai_client import OpenAIClient
    c = OpenAIClient(
        model="deepseek-chat",
        api_key="dummy",
        extra_headers={"X-Custom": "v1"},
    )
    try:
        # httpx.AsyncClient 把 header 名 lowercase 处理；这里只验证我们的值进去了
        hdrs = {k.lower(): v for k, v in c._client.headers.items()}
        assert hdrs.get("x-custom") == "v1"
        assert hdrs.get("authorization") == "Bearer dummy"
    finally:
        await c.aclose()


def test_factory_build_client_flows_extra_headers_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory._build_client(anthropic) 把 cfg.extra_headers 一路传给 AnthropicClient。"""
    captured: dict[str, Any] = {}

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.update(kw)

        async def close(self) -> None:
            return None

    import app.llm.anthropic_client as ac
    import app.llm.factory as factory
    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)
    monkeypatch.setenv("MY_TOK", "sk-magic")

    cfg = {
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
        "extra_headers": {
            "User-Agent": "claude-cli/2.1.185 (external, cli)",
            "X-Proxy-Auth": "${MY_TOK}",
        },
    }
    factory._build_client(cfg, is_fallback=False)
    assert captured["default_headers"] == {
        "User-Agent": "claude-cli/2.1.185 (external, cli)",
        "X-Proxy-Auth": "sk-magic",
    }


def test_factory_model_chain_inherits_extra_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """model_fallbacks 轮转出来的 client 也要继承 extra_headers。"""
    captured: list[dict[str, Any]] = []

    class _FakeAnthropic:
        def __init__(self, **kw: Any) -> None:
            captured.append(kw)

        async def close(self) -> None:
            return None

    import app.llm.anthropic_client as ac
    import app.llm.factory as factory
    monkeypatch.setattr(ac.anthropic, "AsyncAnthropic", _FakeAnthropic)

    cfg = {
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
        "model_fallbacks": ["claude-opus-4-7", "claude-haiku-4-5-20251001"],
        "extra_headers": {"User-Agent": "claude-cli/2.1.185 (external, cli)"},
    }
    chain = factory._build_primary_chain(cfg)
    assert len(chain) == 3
    # 三个 client 都应该带相同的 default_headers
    headers_per_client = [c.get("default_headers") for c in captured]
    assert all(
        h == {"User-Agent": "claude-cli/2.1.185 (external, cli)"}
        for h in headers_per_client
    )
