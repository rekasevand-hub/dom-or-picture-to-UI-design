# -*- coding: utf-8 -*-
"""v2.0 批处理物化：分片/图片去重/字体预载/握手降级/本地 id 映射。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app.services.rendering import adapter_factory
from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter
from src.app.services.rendering.figma_batch_adapter import (
    FigmaBatchAdapter,
    chunk_text,
    collect_fonts,
    image_batches,
    normalize_svg_markup,
)
from src.hybrid import core


def test_chunk_text_keeps_utf8_and_limit() -> None:
    payload = json.dumps({"ops": [{"text": "中文" * 40000}]}, ensure_ascii=False)
    chunks = chunk_text(payload, limit=96 * 1024)
    assert len(chunks) > 1
    assert all(len(c.encode("utf-8")) <= 96 * 1024 for c in chunks)
    assert "".join(chunks) == payload
    assert "\ufffd" not in "".join(chunks), "不能切断多字节字符"


def test_image_batches_respect_limit_and_keep_all() -> None:
    assets = {"a": "x" * 200, "b": "y" * 200, "c": "z" * 200}
    batches = list(image_batches(assets, limit=450))
    assert len(batches) == 2
    flat = [item["sha256"] for batch in batches for item in batch]
    assert flat == ["a", "b", "c"]


def test_collect_fonts_dedupes_base_and_rich_runs() -> None:
    ops = [
        {
            "op": "create_text",
            "params": {
                "fontFamily": '"Noto Sans SC", sans-serif',
                "fontWeight": "normal",
                "richRuns": [
                    {"style": {"fontFamily": '"Noto Sans SC", sans-serif', "fontWeight": "700"}},
                    {"style": {"fontFamily": '"Noto Sans SC", sans-serif', "fontWeight": "700"}},
                ],
            },
        },
        {
            "op": "create_text",
            "params": {"fontFamily": '"Noto Sans SC", sans-serif', "fontWeight": "normal"},
        },
    ]
    fonts = collect_fonts(ops)
    assert len(fonts) == 2, "同 family 的 normal/bold 各一条，且 richRuns 去重"
    assert {f["weight"] for f in fonts} == {"normal", "700"}


def test_normalize_svg_adds_geometry_and_color() -> None:
    svg = '<svg><path d="M0 0" fill="currentColor"/></svg>'
    out = normalize_svg_markup(svg, 24, 16, "#ff0000")
    assert 'viewBox="0 0 24 16"' in out
    assert 'width="24"' in out and 'height="16"' in out
    assert "currentColor" not in out and "#ff0000" in out


def _collect(adapter: FigmaBatchAdapter) -> None:
    frame = adapter._send("create_frame", {"x": 0, "y": 0, "width": 100, "height": 100})
    adapter._send(
        "create_text",
        {
            "parentId": frame,
            "x": 1,
            "y": 2,
            "width": 50,
            "height": 20,
            "text": "hi",
            "fontFamily": "Noto Sans SC",
            "fontWeight": "normal",
        },
    )
    adapter._send(
        "create_image",
        {"parentId": frame, "x": 0, "y": 0, "width": 10, "height": 10, "imageBase64": "aGVsbG8="},
    )
    adapter._send(
        "set_rotation",
        {"nodeId": frame, "angle": 5, "centre": [50, 50]},
    )


def test_batch_adapter_collects_plan_and_submits_chunks(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []

    def fake_send(self, action, params, *, request_id=None):
        sent.append((action, params))
        if action == "bridge_capabilities":
            return {"bridgeBuild": "test", "capabilities": ["materialize_plan"]}
        if action == "materialize_plan":
            return {
                "rootId": "1:2",
                "idMap": {"L1": "1:2", "L2": "1:3"},
                "nodeCount": 3,
                "typeCounts": {"FRAME": 1, "TEXT": 1, "RECTANGLE": 1},
                "emptyTextCount": 0,
                "zeroWidthNonEmptyTextCount": 0,
                "zeroWidthTextCount": 0,
                "silentInterFallbackCount": 0,
                "elapsedMs": 5,
            }
        if action == "preload_fonts":
            return {"loadedCount": 1, "cachedCount": 0, "fallbacks": [], "elapsedMs": 1}
        return {}

    monkeypatch.setattr(FigmaBridgeAdapter, "_send", fake_send)
    monkeypatch.setattr(FigmaBridgeAdapter, "connect", lambda self: None)
    monkeypatch.setattr(FigmaBridgeAdapter, "disconnect", lambda self: None)

    adapter = FigmaBatchAdapter()
    _collect(adapter)
    assert adapter._ops[0]["id"] == "L1"
    image_op = adapter._ops[2]
    assert "imageBase64" not in image_op["params"]
    assert image_op["params"]["imageHashRef"]

    adapter.flush()
    actions = [action for action, _ in sent]
    assert actions[0] == "bridge_capabilities"
    assert "upload_image_assets" in actions
    assert "preload_fonts" in actions
    assert actions.count("plan_chunk") >= 1
    assert actions[-1] == "materialize_plan"
    assert adapter._root_frame_id == "1:2"
    assert adapter.batch_metrics["mode"] == "batch"
    assert adapter.batch_metrics["nodeCount"] == 3


def test_batch_adapter_falls_back_to_legacy_without_capability(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []

    def fake_send(self, action, params, *, request_id=None):
        sent.append((action, params))
        if action == "bridge_capabilities":
            return {"bridgeBuild": "old", "capabilities": []}
        if action == "create_frame":
            return "9:9"
        if action == "create_text":
            return "9:10"
        if action == "create_image":
            return "9:11"
        return {}

    monkeypatch.setattr(FigmaBridgeAdapter, "_send", fake_send)
    monkeypatch.setattr(FigmaBridgeAdapter, "connect", lambda self: None)
    monkeypatch.setattr(FigmaBridgeAdapter, "disconnect", lambda self: None)

    adapter = FigmaBatchAdapter()
    _collect(adapter)
    adapter.flush()
    actions = [action for action, _ in sent]
    assert "plan_chunk" not in actions
    assert actions[1] == "create_frame"
    assert adapter.batch_metrics["mode"] == "legacy-fallback"
    assert adapter._root_frame_id == "9:9"


def test_factory_selects_batch_and_legacy(monkeypatch) -> None:
    monkeypatch.setattr(adapter_factory, "_batch_supported", lambda url: (True, "v20"))
    cfg = SimpleNamespace(figma_bridge_url="ws://x", figma_emitter="auto")
    assert isinstance(adapter_factory.build_adapter("figma", cfg), FigmaBatchAdapter)
    cfg.figma_emitter = "legacy"
    assert not isinstance(adapter_factory.build_adapter("figma", cfg), FigmaBatchAdapter)

    monkeypatch.setattr(adapter_factory, "_batch_supported", lambda url: (False, "old"))
    cfg.figma_emitter = "auto"
    assert not isinstance(adapter_factory.build_adapter("figma", cfg), FigmaBatchAdapter)


def test_emit_dom_passes_emitter_flag(monkeypatch, tmp_path) -> None:
    captured: dict = {}

    def fake_run(cmd, cwd=None, env=None):
        captured["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setenv("FIGMA_EMITTER", "batch")
    html = tmp_path / "page.html"
    html.write_text("<html></html>", encoding="utf-8")
    core.emit_dom(html, tmp_path / "run", tool="figma")
    cmd = captured["cmd"]
    assert "--figma-emitter" in cmd
    assert cmd[cmd.index("--figma-emitter") + 1] == "batch"


def test_config_reads_emitter_env(monkeypatch) -> None:
    from src.config import load_config

    monkeypatch.setenv("FIGMA_EMITTER", "batch")
    assert load_config().figma_emitter == "batch"
    monkeypatch.setenv("FIGMA_EMITTER", "legacy")
    assert load_config().figma_emitter == "legacy"
