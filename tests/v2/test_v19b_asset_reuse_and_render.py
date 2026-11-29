# -*- coding: utf-8 -*-
"""v1.9 收口：素材弃用扣分、media 漏贴、双路真渲染择优、导出复用。"""

from __future__ import annotations

import json
from pathlib import Path

from src.hybrid import core


def _entry(tmp_path: Path, name: str, html: str, w30: float, w15: float) -> dict:
    path = tmp_path / f"{name}.html"
    path.write_text(html, encoding="utf-8")
    gate = {
        "ok": True,
        "reasons": [],
        "hard_reasons": [],
        "soft_reasons": [],
        "warnings": [],
        "media_issues": {"count": 0},
        "anchors": {},
    }
    return {
        "round": 1,
        "html": str(path),
        "browser_png": str(path),
        "metrics": {"within30": w30, "within15": w15, "mean": 10.0},
        "gate": gate,
        "accepted": False,
    }


def test_pick_best_penalises_abandoned_crops(tmp_path) -> None:
    """A 稿像素高 1 分但一张 crop 都没用、B 稿用了 3 张：必须选 B。"""
    assets = [
        {"path": f"assets/crop_{i}.png", "kind": "icon", "width": 40, "height": 40}
        for i in range(3)
    ]
    a = _entry(tmp_path, "a", "<div><i style='background:#28c848'></i></div>", 86.0, 84.0)
    b = _entry(
        tmp_path,
        "b",
        "".join(f'<img src="assets/crop_{i}.png">' for i in range(3)),
        85.0,
        83.0,
    )
    winner, _ = core._pick_best([a, b], assets)
    assert winner is b, "弃用真实切片的稿子不能靠像素分占便宜"


def test_pick_best_keeps_high_score_when_nobody_uses_crops(tmp_path) -> None:
    """同批都没用 crop 时不扣分（没有"别人用了"的对照，不该凭空惩罚）。"""
    assets = [{"path": "assets/crop_0.png", "kind": "icon"}]
    a = _entry(tmp_path, "a", "<div>a</div>", 90.0, 90.0)
    b = _entry(tmp_path, "b", "<div>b</div>", 80.0, 80.0)
    winner, _ = core._pick_best([a, b], assets)
    assert winner is a


def test_media_missing_is_reported() -> None:
    """包里有真值框、DOM 里一张都没贴 → media-missing（t3 medium 漏手机样机的盲区）。"""
    structure = {
        "media_images": [
            {"src": "assets/media_1.png", "box": [1800, 900, 400, 300]},
        ],
        "media_texts": [],
    }
    targets = [
        {"path": "assets/media_0.png", "box": [60, 900, 458, 289]},
        {"path": "assets/media_1.png", "box": [1800, 900, 416, 297]},
    ]
    issues = core.media_placement_issues(structure, {"width": 2544, "height": 1336}, targets)
    kinds = [item["kind"] for item in issues["items"]]
    assert "media-missing" in kinds
    missing = [i for i in issues["items"] if i["kind"] == "media-missing"]
    assert missing[0]["src"] == "assets/media_0.png"


def test_media_fully_placed_has_no_missing() -> None:
    targets = [{"path": "assets/media_0.png", "box": [60, 900, 458, 289]}]
    structure = {
        "media_images": [{"src": "assets/media_0.png", "box": [60, 900, 458, 289]}],
        "media_texts": [],
    }
    issues = core.media_placement_issues(structure, {"width": 2544, "height": 1336}, targets)
    assert issues["count"] == 0


def test_choose_plan_prefers_guard_passed_higher_composite() -> None:
    from src.hybrid import loop

    plans = [
        {
            "tag": "p0",
            "applied": {"applied": [1, 2, 3, 4]},
            "candidate": {"metrics": {"within30": 90, "within15": 88}, "gate": {"hard_reasons": []}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
        {
            "tag": "p1",
            "applied": {"applied": [1]},
            "candidate": {"metrics": {"within30": 91, "within15": 89}, "gate": {"hard_reasons": []}},
            "decision": {"accept": True},
            "ph_after": 0,
        },
    ]
    assert loop._choose_plan(plans)["tag"] == "p1", "过护栏的优先，不按手术条数盲选"


def test_choose_plan_treats_hard_failed_as_last_resort() -> None:
    from src.hybrid import loop

    plans = [
        {
            "tag": "p0",
            "applied": {"applied": [1, 2, 3]},
            "candidate": {"metrics": {"within30": 95, "within15": 94}, "gate": {"hard_reasons": ["canvas-overflow"]}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
        {
            "tag": "p1",
            "applied": {"applied": [1]},
            "candidate": {"metrics": {"within30": 88, "within15": 86}, "gate": {"hard_reasons": []}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
    ]
    assert loop._choose_plan(plans)["tag"] == "p1"


def test_empty_burn_threshold_is_45s() -> None:
    assert core.EMPTY_BURN_SECONDS == 45.0
    # 分档看门狗：Claude-low 60s、medium/high（含裸 ID）100s、DeepSeek 45s
    assert core._empty_burn_for("claude-sonnet-5-5-low") == 60.0
    assert core._empty_burn_for("claude-opus-5-5-medium") == 100.0
    assert core._empty_burn_for("claude-opus-5-5") == 100.0
    assert core._empty_burn_for("deepseek-v4.1-flash") == 45.0


def test_placeholder_radar_covers_large_solid_blocks() -> None:
    """雷达必须能看见 76px 的 `.ic` 与渐变填充（否则 t3 的 22 个方块全漏）。"""
    import inspect

    source = inspect.getsource(core)
    assert "rect.width > 110" in source
    assert "indexOf('url(') >= 0" in source
    assert "bigBlock && !solidFill && !gradientFill" in source


def test_reuse_dom_figma_export(tmp_path) -> None:
    run_dir = tmp_path / "run_figma"
    (run_dir / "figma").mkdir(parents=True)
    png = run_dir / "figma" / "export.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 8192)
    reused = core.reuse_dom_figma_export(run_dir)
    assert reused and reused["exit"] == 0 and reused["reused_dom_export"] is True
    assert Path(reused["export_png"]) == png

    png.write_bytes(b"tiny")
    assert core.reuse_dom_figma_export(run_dir) is None, "太小的文件不算有效导出"


def test_call_vision_builds_client_from_route_channel(monkeypatch) -> None:
    """route 的 base_url/api_key 必须真正生效：否则 Claude 会被发到 DeepSeek 网关 404。"""
    import types

    import openai

    seen: dict = {}

    class _Completions:
        @staticmethod
        def create(**payload):
            element = types.SimpleNamespace(content="<html>ok</html>", reasoning_content="")
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=element, finish_reason="stop")],
                usage=None,
            )

    def fake_openai(**kwargs):
        seen.update(kwargs)
        return types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=_Completions())
        )

    monkeypatch.setattr(openai, "OpenAI", fake_openai)
    cfg = types.SimpleNamespace(
        vision_api_key="k1",
        vision_base_url="https://acctoken.example/v1",
        vision_model="deepseek-v4.1-flash",
        vision_timeout=5,
        vision_temperature=0.1,
        vision_max_tokens=2000,
    )
    route = {
        "model": "claude-sonnet-5-5",
        "params": {"extra_body": {}},
        "base_url": "http://127.0.0.1:8045/v1",
        "api_key": "k2",
        "effort": "none",
        "family": "claude",
        "role": "flagship:loop:sonnet",
    }
    text, _usage, _info = core.call_vision(
        [{"role": "user", "content": "hi"}], cfg, stream=False, route=route
    )
    assert seen["base_url"] == "http://127.0.0.1:8045/v1"
    assert seen["api_key"] == "k2"
    assert "<html>" in text


def test_dual_patch_survives_main_route_429(monkeypatch) -> None:
    """Claude 路 429/502 时，另一路 deepseek 必须照常产出（不能整轮 model-error）。"""
    from src.hybrid import loop

    def fake_call(messages, cfg, route, max_tokens, effort, stream):
        if route and route.get("role") == "main":
            raise RuntimeError("429 rate limited")
        return ("<html>alt-patch</html>", {}, {"model": "deepseek-v4.1-flash"})

    monkeypatch.setattr(loop, "_call_patch", fake_call)
    main, alt, errors = loop._dual_patch(
        [], None, {"role": "main"}, {"role": "alt"}, 100, "low", True
    )
    assert main[0] == "<html>alt-patch</html>"
    assert alt is None and errors


def test_dual_patch_falls_back_to_deepseek_when_both_fail(monkeypatch) -> None:
    """两路全挂：用 deepseek(none) 补位一次；仍失败才向上抛。"""
    from src.hybrid import loop

    seen: list[str] = []

    def fake_call(messages, cfg, route, max_tokens, effort, stream):
        role = (route or {}).get("role") or "none"
        seen.append(str(role))
        if role != "fallback":
            raise RuntimeError("502 quota exhausted")
        return ("<html>fallback</html>", {}, {"model": "deepseek-v4.1-flash"})

    monkeypatch.setattr(loop, "_call_patch", fake_call)
    monkeypatch.setattr(
        loop.core,
        "_fallback_route",
        lambda env=None: {"role": "fallback", "model": "deepseek-v4.1-flash", "params": {}},
    )
    main, alt, errors = loop._dual_patch(
        [], None, {"role": "main"}, {"role": "alt"}, 100, "low", True
    )
    assert main[0] == "<html>fallback</html>"
    assert alt is None and "fallback" in " ".join(seen)


def test_cost_prices_suffixed_models_and_skips_synthetic_final() -> None:
    from src.hybrid import tiers

    rows = [
        {"model": "claude-opus-5-5-medium", "prompt_tokens": 1000, "completion_tokens": 1000},
        {"model": "claude-sonnet-5-5-low", "prompt_tokens": 1000, "completion_tokens": 1000},
    ]
    ledger = tiers.estimate_cost(rows)
    assert len(ledger["rows"]) == 2, "带思考后缀的模型不能被跳过"
    assert [r["priced_as"] for r in ledger["rows"]] == ["claude-opus-5-5", "claude-sonnet-5-5"]

    composition = {
        "rounds": [
            {"tokens": {"prompt_tokens": 100, "completion_tokens": 100}, "call": {"model": "deepseek-v4.1-flash"}},
            {
                "synthetic": True,
                "tokens": {"prompt_tokens": 100, "completion_tokens": 100},
                "call": {"model": "deepseek-v4.1-flash"},
            },
        ],
        "loop_trace": {"rounds": []},
    }
    cost = core._cost_ledger(composition, {"tier": "flagship", "price_usd": 0.7})
    assert cost["calls"] == 1, "final 复制条目不能重复计费"


def test_resume_dedupe_drops_final_copy_and_duplicate_calls() -> None:
    rounds = [
        {"html": "r11.html", "call": {"model": "x", "request_seconds": 1}, "tokens": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"html": "final.html", "call": {"model": "x", "request_seconds": 1}, "tokens": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"html": "r12.html", "call": {"model": "x", "request_seconds": 1}, "tokens": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"html": "r13.html", "synthetic": True, "call": {"model": "y"}, "tokens": {}},
    ]
    kept = core._dedupe_rounds(rounds)
    assert [Path(e["html"]).name for e in kept] == ["r11.html"]


def test_cost_prices_actual_model_after_downgrade() -> None:
    """跨模型降档后 route 仍是 Claude，但实际跑的是 deepseek：必须按 deepseek 计价。"""
    composition = {
        "rounds": [
            {
                "tokens": {"prompt_tokens": 10000, "completion_tokens": 2000},
                "call": {
                    "model": "deepseek-v4.1-flash",
                    "route": {"model": "claude-opus-5-5-low"},
                },
            }
        ],
        "loop_trace": {"rounds": []},
    }
    cost = core._cost_ledger(composition, {"tier": "flagship", "price_usd": 0.7})
    assert cost["rows"][0]["priced_as"] == "deepseek-v4.1-flash"
    assert cost["raw_usd"] < 0.01, "不能按 opus 价格计费"


def test_escalation_gets_a_round_before_early_stop() -> None:
    from src.hybrid import loop

    # 连续两轮回滚 → 先给一次 opus-medium 破局，而不是直接 no-progress
    assert loop.should_escalate(2, True, False) is True
    assert loop.should_escalate(2, False, False) is False
    assert loop.should_escalate(2, True, True) is False, "升档只给一次"
