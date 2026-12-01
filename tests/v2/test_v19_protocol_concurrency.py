# -*- coding: utf-8 -*-
"""v1.9.0 工程层：思考档协议映射 / 熔断降档 / 三档配置 / 桥接自愈。"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from src.app.services.rendering import bridge_guard
from src.hybrid import core, protocol, tiers


# ── 一、思考档协议映射 ────────────────────────────────────────────────────


def test_claude_effort_uses_model_suffix_not_param() -> None:
    model, params = protocol.resolve_model_thinking("claude-sonnet-5-5", "low")
    assert model == "claude-sonnet-5-5-low"
    assert params == {}, "Claude 靠模型名后缀切档，不能再传 reasoning_effort"


def test_claude_none_and_low_both_land_on_low_suffix() -> None:
    """裸 ID 等价 -high：none/low 都必须发 -low，绝不发裸 ID。"""
    for effort in ("none", "low", ""):
        model, params = protocol.resolve_model_thinking("claude-opus-5-5", effort)
        assert model == "claude-opus-5-5-low", (effort, model)
        assert params == {}
    model, _ = protocol.resolve_model_thinking("claude-opus-5-5-medium", "none")
    assert model == "claude-opus-5-5-low"


def test_claude_medium_and_high_suffixes() -> None:
    assert protocol.resolve_model_thinking("claude-sonnet-5-5", "medium")[0] == "claude-sonnet-5-5-medium"
    assert protocol.resolve_model_thinking("claude-sonnet-5-5", "high")[0] == "claude-sonnet-5-5-high"
    assert protocol.resolve_model_thinking("claude-sonnet-5-5", "max")[0] == "claude-sonnet-5-5-high"


def test_claude_downgrade_medium_to_low() -> None:
    model, params = protocol.downgrade_to_none("claude-opus-5-5-medium")
    assert model == "claude-opus-5-5-low" and params == {}


def test_claude_downgrade_low_crosses_to_deepseek_never_bare() -> None:
    """-low 再熔断严禁剥后缀回裸 ID（等于升回 high），必须跨模型 deepseek(none)。"""
    model, params = protocol.downgrade_to_none("claude-sonnet-5-5-low")
    assert model == protocol.CROSS_FALLBACK_MODEL == "deepseek-v4.1-flash"
    assert params["extra_body"]["reasoning_effort"] == "none"


def test_claude_bare_downgrade_goes_to_low_not_bare() -> None:
    model, _ = protocol.downgrade_to_none("claude-opus-5-5")
    assert model == "claude-opus-5-5-low"


def test_claude_idempotent_when_suffix_already_present() -> None:
    model, _ = protocol.resolve_model_thinking("claude-sonnet-5-5-low", "low")
    assert model == "claude-sonnet-5-5-low", "已带后缀的 ID 不应拼成 -low-low"


def test_deepseek_none_sends_explicit_disable() -> None:
    model, params = protocol.resolve_model_thinking("deepseek-v4.1-flash", "none")
    assert model == "deepseek-v4.1-flash"
    assert params["extra_body"]["reasoning_effort"] == "none"
    assert params["extra_body"]["thinking"]["type"] == "disabled"
    # openai==1.3.5 不认顶层 reasoning_effort（会 TypeError），只能走 extra_body
    assert "reasoning_effort" not in params


def test_deepseek_medium_maps_to_low() -> None:
    _, params = protocol.resolve_model_thinking("deepseek-v4.1-flash", "medium")
    assert params["extra_body"]["reasoning_effort"] == "low", "该族没有 medium 档"


def test_deepseek_low_passes_through() -> None:
    _, params = protocol.resolve_model_thinking("deepseek-v4.1-flash", "low")
    assert params["extra_body"]["reasoning_effort"] == "low"


def test_route_spec_normalises_redundant_suffix() -> None:
    spec = protocol.route_spec("claude-sonnet-5-5-low", "low", role="loop")
    assert spec["model"] == "claude-sonnet-5-5-low"
    assert spec["family"] == "claude"
    assert spec["role"] == "loop"


# ── 二、流式空烧熔断 ──────────────────────────────────────────────────────


def _chunk(content=None, reasoning=None, finish=None):
    delta = SimpleNamespace(content=content, reasoning_content=reasoning)
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


class _FakeStream:
    def __init__(self, chunks, delay=0.0):
        self.chunks, self.delay = chunks, delay

    def __iter__(self):
        for item in self.chunks:
            if self.delay:
                time.sleep(self.delay)
            yield item


class _FakeClient:
    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **payload):
        self.calls.append(payload)
        return self.scripts.pop(0)(payload)


def test_stream_call_flags_empty_burn_without_content() -> None:
    thoughts = [_chunk(reasoning="思考……") for _ in range(60)]
    client = _FakeClient([lambda payload: _FakeStream(thoughts, delay=0.02)])
    sink: dict = {}
    started = time.time()
    text, thinking, usage, finish, aborted = core._stream_call(
        client, {"stream": True}, empty_burn_seconds=0.2, sink=sink
    )
    assert text == "" and aborted is False
    assert sink["empty_burn"] is True
    assert finish == "aborted_empty_burn"
    assert time.time() - started < 1.0, "必须在阈值后立刻断开，不能读完整条流"


def test_stream_call_does_not_abort_once_content_started() -> None:
    chunks = [_chunk(content="<html>")] + [_chunk(reasoning="再想想") for _ in range(30)]
    client = _FakeClient([lambda payload: _FakeStream(chunks, delay=0.02)])
    sink: dict = {}
    text, *_rest = core._stream_call(
        client, {"stream": True}, empty_burn_seconds=0.2, sink=sink
    )
    assert text == "<html>"
    assert sink["empty_burn"] is False


def test_call_vision_downgrades_to_none_after_empty_burn(monkeypatch) -> None:
    """第一次只思考 → 熔断 → 自动降档 none 重发并成功收口。"""
    monkeypatch.setitem(core.LLM_OPTIONS, "empty_burn_seconds", 0.15)
    monkeypatch.setitem(core.LLM_OPTIONS, "disable_thinking", False)
    monkeypatch.setitem(core.LLM_OPTIONS, "reasoning_effort", "")
    monkeypatch.setitem(core.LLM_OPTIONS, "max_tokens", 0)
    monkeypatch.setitem(core.LLM_OPTIONS, "stream", True)

    thoughts = [_chunk(reasoning="狂想") for _ in range(40)]
    ok = [_chunk(content="<html>ok</html>", finish="stop")]
    client = _FakeClient(
        [
            lambda payload: _FakeStream(thoughts, delay=0.02),
            lambda payload: _FakeStream(ok, delay=0.0),
        ]
    )
    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: client)
    cfg = SimpleNamespace(
        vision_api_key="k",
        vision_base_url="http://127.0.0.1:1/v1",
        vision_model="deepseek-v4.1-flash",
        vision_timeout=5,
        vision_temperature=0.1,
        vision_max_tokens=20000,
    )
    route = protocol.route_spec("deepseek-v4.1-flash", "low", role="loop")
    text, usage, info = core.call_vision(
        [{"role": "user", "content": "hi"}], cfg, max_tokens=20000, route=route
    )
    assert text == "<html>ok</html>"
    assert info["empty_burn_hits"] == 1
    assert client.calls[1]["extra_body"]["reasoning_effort"] == "none", "降档后必须显式关思考"


# ── 三、三档配置与成本 ────────────────────────────────────────────────────


def test_tiers_expand_to_expected_routes() -> None:
    env = {
        "VISION_BASE_URL": "https://www.acctoken.com/v1",
        "VISION_API_KEY": "x",
        "VISION_BASE_URL_ANTHROPIC": "http://127.0.0.1:8045/v1",
        "VISION_API_KEY_ANTHROPIC": "y",
    }
    eco = tiers.build_routes("economy", "r1", env)
    assert len(eco) == 1 and eco[0]["model"] == "deepseek-v4.1-flash"
    assert tiers.build_routes("economy", "loop", env) == []

    med = tiers.build_routes("medium", "r1", env)
    # 4 路：flash 单页成本 ~$0.0016，多一路墙钟几乎不增，但能压 t3 的下限方差
    assert len(med) == 4 and {r["effort"] for r in med} == {"none"}
    med_loop = tiers.build_routes("medium", "loop", env)
    # 双 none + 温度异构：low 档在长上下文里会先烧思考（v1.9 首测 15 次空烧）
    assert [r["effort"] for r in med_loop] == ["none", "none"]
    assert [r["params"].get("temperature") for r in med_loop] == [0.2, 0.75]

    flag = tiers.build_routes("flagship", "r1", env)
    # Claude 5.5 裸 ID 等价 -high：R1 的 opus 用 -medium、sonnet 用 -low，禁裸/禁 high
    assert [r["model"] for r in flag] == [
        "claude-opus-5-5-medium",
        "claude-sonnet-5-5-low",
        "deepseek-v4.1-flash",
    ]
    assert [r["effort"] for r in flag] == ["medium", "low", "none"]
    flag_loop = tiers.build_routes("flagship", "loop", env)
    assert [r["model"] for r in flag_loop] == ["claude-sonnet-5-5-low", "deepseek-v4.1-flash"]
    assert [r["effort"] for r in flag_loop] == ["low", "none"], "flash 走 none，避免每轮 45s 空烧"
    esc = tiers.build_routes("flagship", "escalation", env)
    assert esc and esc[0]["model"] == "claude-opus-5-5-medium"


def test_tier_price_and_cost_estimate() -> None:
    assert tiers.get_tier("economy")["price_usd"] == 0.20
    assert tiers.get_tier("medium")["price_usd"] == 0.50
    assert tiers.get_tier("flagship")["price_usd"] == 0.70
    ledger = tiers.estimate_cost(
        [
            {
                "model": "deepseek-v4.1-flash",
                "prompt_tokens": 100000,
                "completion_tokens": 20000,
                "reasoning_tokens": 0,
                "reasoning_chars": 0,
            },
            {
                "model": "claude-sonnet-5-5-low",
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "reasoning_chars": 2200,
            },
        ]
    )
    # 思考后缀按裸模型名计价：sonnet-5-5-low 不能被跳过
    assert len(ledger["rows"]) == 2
    assert ledger["rows"][1]["priced_as"] == "claude-sonnet-5-5"
    assert ledger["raw_usd"] > 0
    assert ledger["discounted_usd"] == pytest.approx(ledger["raw_usd"] * tiers.DISCOUNT_RATE)


# ── 四、桥接自愈 ──────────────────────────────────────────────────────────


def test_bridge_guard_returns_immediately_when_port_open(monkeypatch) -> None:
    monkeypatch.setattr(bridge_guard, "port_open", lambda host, port, timeout=0.4: True)
    result = bridge_guard.ensure_bridge_running("ws://127.0.0.1:8765/command")
    assert result["available"] is True and result["spawned"] is False
    assert result["waited_seconds"] == 0.0


def test_bridge_guard_spawns_and_waits(monkeypatch) -> None:
    calls = {"spawn": 0, "probe": 0}

    def fake_open(host, port, timeout=0.4):
        calls["probe"] += 1
        return calls["probe"] > 2      # 前两次探测失败，之后通

    monkeypatch.setattr(bridge_guard, "port_open", fake_open)
    monkeypatch.setattr(bridge_guard, "_spawn_server", lambda log_path=None: calls.__setitem__("spawn", calls["spawn"] + 1) or object())
    monkeypatch.setattr(bridge_guard, "POLL_SECONDS", 0.01)
    result = bridge_guard.ensure_bridge_running("ws://127.0.0.1:8765/cmd", wait_seconds=1.0)
    assert calls["spawn"] == 1
    assert result["available"] is True and result["spawned"] is True


def test_bridge_guard_reports_unavailable_without_spawn(monkeypatch) -> None:
    monkeypatch.setattr(bridge_guard, "port_open", lambda *a, **k: False)
    monkeypatch.setattr(bridge_guard, "POLL_SECONDS", 0.01)
    result = bridge_guard.ensure_bridge_running(
        "ws://127.0.0.1:8765/cmd", wait_seconds=0.05, spawn=False
    )
    assert result["available"] is False and result["spawned"] is False


def test_connection_refused_detection() -> None:
    from src.app.services.rendering import figma_adapter

    assert figma_adapter._looks_like_connection_refused(ConnectionRefusedError())
    assert figma_adapter._looks_like_connection_refused(
        OSError("[WinError 10061] No connection could be made")
    )
    assert not figma_adapter._looks_like_connection_refused(ValueError("bad token"))


def test_claude_low_burn_crosses_to_deepseek_client(monkeypatch) -> None:
    """Claude-low 空烧后必须换到 deepseek 的客户端，而不是拿 Claude 中转发 deepseek 名。"""
    import openai

    monkeypatch.setitem(core.LLM_OPTIONS, "empty_burn_seconds", 0.12)
    monkeypatch.setitem(core.LLM_OPTIONS, "disable_thinking", False)
    monkeypatch.setitem(core.LLM_OPTIONS, "reasoning_effort", "")
    monkeypatch.setitem(core.LLM_OPTIONS, "max_tokens", 0)
    monkeypatch.setitem(core.LLM_OPTIONS, "stream", True)

    thoughts = [_chunk(reasoning="狂想") for _ in range(30)]
    ok = [_chunk(content="<html>fb</html>", finish="stop")]
    made: list[dict] = []

    def fake_openai(**kwargs):
        made.append(kwargs)
        script = (lambda p: _FakeStream(thoughts, delay=0.02)) if len(made) == 1 else (
            lambda p: _FakeStream(ok, delay=0.0)
        )
        return _FakeClient([script])

    monkeypatch.setattr(openai, "OpenAI", fake_openai)
    cfg = SimpleNamespace(
        vision_api_key="claude-key",
        vision_base_url="http://127.0.0.1:8045/v1",
        vision_model="claude-sonnet-5-5-low",
        vision_timeout=5,
        vision_temperature=0.1,
        vision_max_tokens=20000,
    )
    route = protocol.route_spec("claude-sonnet-5-5", "low", role="flagship:loop:sonnet")
    text, _usage, info = core.call_vision(
        [{"role": "user", "content": "hi"}], cfg, max_tokens=20000, route=route
    )
    assert text == "<html>fb</html>"
    assert info["empty_burn_hits"] == 1
    assert len(made) == 2, "跨模型降档必须重建客户端"
    assert "8045" in made[0]["base_url"]
    assert "8045" not in made[1]["base_url"], "第二发必须换到 DeepSeek 网关"
    assert info["model"] == "deepseek-v4.1-flash"


def test_claude_medium_burn_chain_medium_low_deepseek(monkeypatch) -> None:
    """medium 空烧 → low；low 再空烧 → deepseek(none)，两级链必须走完。"""
    import openai

    monkeypatch.setitem(core.LLM_OPTIONS, "empty_burn_seconds", 0.12)
    monkeypatch.setitem(core.LLM_OPTIONS, "disable_thinking", False)
    monkeypatch.setitem(core.LLM_OPTIONS, "reasoning_effort", "")
    monkeypatch.setitem(core.LLM_OPTIONS, "max_tokens", 0)
    monkeypatch.setitem(core.LLM_OPTIONS, "stream", True)

    thoughts = [_chunk(reasoning="狂想") for _ in range(30)]
    ok = [_chunk(content="<html>done</html>", finish="stop")]
    made: list[dict] = []

    def fake_openai(**kwargs):
        made.append(kwargs)
        if len(made) == 1:
            # 同一个客户端先 medium 烧、再 low 烧
            return _FakeClient(
                [
                    lambda p: _FakeStream(thoughts, delay=0.02),
                    lambda p: _FakeStream(thoughts, delay=0.02),
                ]
            )
        return _FakeClient([lambda p: _FakeStream(ok, delay=0.0)])

    monkeypatch.setattr(openai, "OpenAI", fake_openai)
    cfg = SimpleNamespace(
        vision_api_key="claude-key",
        vision_base_url="http://127.0.0.1:8045/v1",
        vision_model="claude-opus-5-5-medium",
        vision_timeout=5,
        vision_temperature=0.1,
        vision_max_tokens=20000,
    )
    route = protocol.route_spec("claude-opus-5-5", "medium", role="flagship:r1:opus")
    text, _usage, info = core.call_vision(
        [{"role": "user", "content": "hi"}], cfg, max_tokens=20000, route=route
    )
    assert text == "<html>done</html>"
    assert info["empty_burn_hits"] == 2
    assert info["model"] == "deepseek-v4.1-flash"
    assert len(made) == 2 and "8045" not in made[1]["base_url"]


def test_flagship_routes_never_emit_bare_or_high() -> None:
    """商业预设的 Claude 路由只能是 -low / -medium，裸 ID 与 -high 一律禁止。"""
    env = {
        "VISION_BASE_URL": "https://www.acctoken.com/v1",
        "VISION_API_KEY": "x",
        "VISION_BASE_URL_ANTHROPIC": "http://127.0.0.1:8045/v1",
        "VISION_API_KEY_ANTHROPIC": "y",
    }
    for stage in ("r1", "loop", "escalation"):
        for route in tiers.build_routes("flagship", stage, env):
            model = route["model"]
            if "claude" in model:
                assert model.endswith(("-low", "-medium")), model
                assert model not in ("claude-opus-5-5", "claude-sonnet-5-5")
