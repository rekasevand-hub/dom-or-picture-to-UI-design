# -*- coding: utf-8 -*-
"""`--route omni-cv --tool figma` 的端到端真机导出（P1）。

`RenderingController.render` 原本只 `render_design()`（往 Figma 里画），**不导出**；
hybrid 路线自己有 `export_figma()`，而 omni-cv / dom 走主入口时拿不到 `export.png`。
这里用假适配器验证：画完会调 `export_frame`、PNG 落盘、连接照常关闭、异常不吞。
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.app.controllers import rendering_controller as rc


def _png_bytes() -> bytes:
    image = np.zeros((8, 6, 3), np.uint8)
    image[:, :, 2] = 200
    ok, buffer = cv2.imencode(".png", image)
    assert ok
    return buffer.tobytes()


class _FakeFigmaAdapter:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.frames: list[dict] = []
        self.export_calls: list[dict] = []
        self.connected = False
        self.rendered = None

    def connect(self) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def create_frame(self, spec):
        self.frames.append(spec)
        return "1:%d" % len(self.frames)

    def render_design(self, design) -> None:
        # 真实 `adapter_base.render_design` 第一步就是建根画板（导出要靠它）
        self.create_frame({"name": "root"})
        self.rendered = design
        # 模拟真实适配器：画完会 flush（原实现里 flush = 断开连接）
        self.flush()

    def flush(self) -> None:
        raise AssertionError("render 期间 flush 应被临时置空，否则会在导出前断开连接")

    def _send(self, action, payload):
        assert action == "export_frame"
        self.export_calls.append(payload)
        return {"base64": base64.b64encode(self.payload).decode("ascii")}


class _AxureLikeAdapter:
    """没有 `_send` / 画板：走 .rp，不该触发导出。"""

    def __init__(self) -> None:
        self.render_calls = 0

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def render_design(self, design) -> None:
        self.render_calls += 1


def _config(tmp_path):
    return SimpleNamespace(output_dir=tmp_path, delivery_profile="legacy")


def test_render_exports_figma_png(tmp_path, monkeypatch) -> None:
    adapter = _FakeFigmaAdapter(_png_bytes())
    monkeypatch.setattr(rc, "build_adapter", lambda tool, config: adapter)

    controller = rc.RenderingController(_config(tmp_path))
    controller.render({"elements": []}, "figma")

    target = tmp_path / "figma" / "export.png"
    assert target.is_file()
    assert target.read_bytes() == adapter.payload
    assert adapter.export_calls and adapter.export_calls[0]["nodeId"] == "1:1"
    assert adapter.export_calls[0]["scale"] == 1
    assert adapter.connected is False  # finally 里照常断开


def test_export_failure_does_not_break_the_render(tmp_path, monkeypatch, capsys) -> None:
    class _BadExport(_FakeFigmaAdapter):
        def _send(self, action, payload):
            raise RuntimeError("bridge down")

    adapter = _BadExport(_png_bytes())
    monkeypatch.setattr(rc, "build_adapter", lambda tool, config: adapter)
    rc.RenderingController(_config(tmp_path)).render({"elements": []}, "figma")
    assert not (tmp_path / "figma" / "export.png").exists()
    assert adapter.connected is False


def test_non_figma_adapter_is_untouched(tmp_path, monkeypatch) -> None:
    adapter = _AxureLikeAdapter()
    monkeypatch.setattr(rc, "build_adapter", lambda tool, config: adapter)
    rc.RenderingController(_config(tmp_path)).render({"elements": []}, "axure")
    assert adapter.render_calls == 1
    assert not (tmp_path / "figma").exists()


def test_render_error_still_disconnects(tmp_path, monkeypatch) -> None:
    class _Boom(_FakeFigmaAdapter):
        def render_design(self, design):
            raise ValueError("design invalid")

    adapter = _Boom(_png_bytes())
    monkeypatch.setattr(rc, "build_adapter", lambda tool, config: adapter)
    with pytest.raises(ValueError):
        rc.RenderingController(_config(tmp_path)).render({"elements": []}, "figma")
    assert adapter.connected is False
    assert not (tmp_path / "figma" / "export.png").exists()
