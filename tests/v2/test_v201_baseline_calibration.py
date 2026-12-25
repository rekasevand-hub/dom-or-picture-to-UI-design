"""v2.0.1 文字竖向基线校准（DOM 路线）+ 空文本体检拆分。

物理关系（211 条真机样本反解）：
    浏览器基线 = textEmBox.y + ascent      （canvas 字体度量，采集端已落盘）
    Figma 基线 = 节点 y + 1em              （自动宽度单行文本）
    ⇒ 需要的下移量 = ascent − fontSize    （26px 字 4px、44px 字 6px，随字号线性）

`omni-cv` 按 OCR 墨迹框定位，spec 里没有 `textBaseline`，校准必须整体跳过。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.app.services.rendering import figma_adapter
from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter


class _StubAdapter(FigmaBridgeAdapter):
    """只测排版决策：不连桥，两个抽象方法给空实现。"""

    def create_image(self, *args, **kwargs):  # pragma: no cover - 不参与本测试
        return None

    def flush(self, *args, **kwargs):  # pragma: no cover
        return {}


def _adapter() -> FigmaBridgeAdapter:
    return _StubAdapter(bridge_url="ws://127.0.0.1:1/none", timeout=0.01)


def _spec(**over) -> dict:
    spec = {
        "x": 121,
        "y": 309,
        "width": 168,
        "height": 37,
        "text": "恒生指数(HSI)",
        "textEmBox": [121, 309, 168, 37],
        "textEmLines": 1,
        "singleLine": True,
        "style": {"fontSize": 26, "lineHeight": 44},
        "textBaseline": {"y": 339, "ascent": 30, "descent": 7, "method": "canvas-font-metrics"},
        "baselineSource": "browser-measured",
        "measuredLines": [{"text": "恒生指数(HSI)", "box": [121, 309, 168, 37]}],
    }
    spec.update(over)
    return spec


def _local(**over) -> dict:
    local = {"x": 121, "y": 309, "width": 168, "height": 37, "fontSize": 26, "text": "恒生指数(HSI)"}
    local.update(over)
    return local


# ── 纯函数：偏移量 ───────────────────────────────────────────────────────


def test_offset_is_ascent_minus_one_em() -> None:
    """26px 字：ascent 30 → 下移 4px；44px 字：ascent 52 → 下移 8px。"""
    assert figma_adapter._dom_baseline_offset(_spec(), 26) == pytest.approx(4.0)
    big = _spec(textBaseline={"y": 392, "ascent": 52, "descent": 11, "method": "canvas-font-metrics"})
    assert figma_adapter._dom_baseline_offset(big, 44) == pytest.approx(8.0)


def test_offset_requires_browser_measured_baseline() -> None:
    """omni-cv 没有 textBaseline → 返回 None，坐标一个像素都不许动。"""
    assert figma_adapter._dom_baseline_offset(_spec(textBaseline=None), 26) is None
    assert figma_adapter._dom_baseline_offset(_spec(textBaseline={}), 26) is None


def test_offset_ignores_non_canvas_metrics() -> None:
    spec = _spec(textBaseline={"y": 339, "ascent": 30, "method": "estimated"})
    assert figma_adapter._dom_baseline_offset(spec, 26) is None


def test_offset_rejects_absurd_values() -> None:
    """ascent 与 1em 差 0.35em 以上说明度量坏了，宁可不动。"""
    spec = _spec(textBaseline={"y": 339, "ascent": 120, "method": "canvas-font-metrics"})
    assert figma_adapter._dom_baseline_offset(spec, 26) is None


# ── 代码路径：只有 DOM 路线被校准 ────────────────────────────────────────


def test_text_render_spec_moves_dom_text_down() -> None:
    adapter = _adapter()
    rendered = adapter._text_render_spec(_spec(), _local(), (0, 0))
    assert rendered["y"] == 313, "309 + (30 − 26) = 313"
    assert rendered["baselineCalibrated"] == 4.0


def test_text_render_spec_respects_origin() -> None:
    adapter = _adapter()
    # em 框/基线是绝对坐标，父级原点 (100,200) → 局部 109，再下移 4
    spec = _spec(textBaseline={"y": 339, "ascent": 30, "method": "canvas-font-metrics"})
    rendered = adapter._text_render_spec(spec, _local(x=21, y=109), (100, 200))
    assert rendered["y"] == 113, "em 框局部化 109，再下移 4"


def test_text_render_spec_leaves_image_route_untouched() -> None:
    """无 textBaseline（omni-cv / 纯图像测量）时 y 保持 em 框顶边。"""
    adapter = _adapter()
    spec = _spec(textBaseline=None, baselineSource=None, measuredLines=None)
    rendered = adapter._text_render_spec(spec, _local(), (0, 0))
    assert rendered["y"] == 309
    assert "baselineCalibrated" not in rendered


def test_text_render_spec_skips_multiline_without_baseline() -> None:
    adapter = _adapter()
    spec = _spec(
        textBaseline=None,
        singleLine=False,
        textEmLines=3,
        text="a\nb\nc",
        measuredLines=[{"text": "a", "box": [121, 309, 168, 37]}] * 3,
    )
    rendered = adapter._text_render_spec(spec, _local(text="a\nb\nc"), (0, 0))
    assert "baselineCalibrated" not in rendered


# ── code.js：空文本体检拆分 + build 号 ────────────────────────────────────


def test_bridge_build_bumped_for_baseline_release() -> None:
    """build 号必须随每次插件改动递进：探针靠它确认设计师真的重载了插件。

    只钉"格式 + 不等于上一版"，具体日期由当轮改动负责（否则每版都要改这条单测，
    而改单测又会盖掉"忘了改 build 号"这个真正的护栏作用）。
    """
    source = Path("figma_bridge/code.js").read_text(encoding="utf-8")
    assert 'BRIDGE_BUILD = "2026-12-25-v310-headless-plan-import"' in source
    assert 'BRIDGE_BUILD = "2026-12-13-v270-bridge-upgrade"' not in source
    assert 'BRIDGE_BUILD = "2026-12-01-v201-baseline"' not in source


def test_audit_splits_empty_and_zero_width_text() -> None:
    source = Path("figma_bridge/code.js").read_text(encoding="utf-8")
    assert "emptyTextCount" in source and "zeroWidthNonEmptyTextCount" in source
    # 合成值保留向后兼容
    assert "zeroWidthTextCount: emptyTextCount + zeroWidthNonEmptyTextCount" in source
    assert 'raw.trim() === ""' in source


def test_batch_adapter_surfaces_split_counters() -> None:
    source = Path("src/app/services/rendering/figma_batch_adapter.py").read_text(encoding="utf-8")
    assert '"emptyTextCount"' in source
    assert '"zeroWidthNonEmptyTextCount"' in source
