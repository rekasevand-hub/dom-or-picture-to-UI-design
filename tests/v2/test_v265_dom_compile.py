# -*- coding: utf-8 -*-
"""v2.6.5 DOM 编译器收口：CSS `zoom` 视觉尺度统一传导。

t10（ACCTOKEN 模型广场）的"全页文字缩水 1/1.554"不是 VF 字重问题，而是 Chromium 的
`zoom` 不进 computed 样式：`getComputedStyle().fontSize` 仍是 `54px`，`rect` 却是缩放后
的 99px 高。v2.6.5 把 `zoom` 并进视觉尺度，一处覆盖字号/行高/字距/圆角/边框/阴影，
并单独处理伪元素尺寸与 Canvas 基线。

本文件的不变量（每条都有正反两面）：
1. `ownZoomOf` 只取**本层** computed `zoom`；`zoomScaleOf` 沿祖先链累乘 —— 嵌套
   `zoom:1.5 > zoom:2` 的元素得到 3，不是 2（漏祖先）也不是 4.5（own 双乘）。
2. `zoom==1` 恒等：字号/圆角/边框与 CSS 明文逐位相同（熟图零漂移）。
3. `zoom` 与 `transform: scale` 协同且**各算一次**：`zoom:1.5 + scale(2)` 的视觉尺度是
   3；`getComputedStyle().transform` 里不含 zoom，所以不会二次相乘。
4. 伪元素（`::after`）的宽高/偏移只乘 `zoom`，**不乘 `transform`**：`transform` 只改
   绘制、不改布局盒，混乘会把 p5/p6 这类用 `transform: scale` 适配的页面画歪。
5. `textBaseline` 的 ascent/descent 按 `zoomScaleOf` 换算：Canvas 度量用的是未缩放
   `fontSize`，行框却来自已缩放 rect，不换算基线会低 `(zoom−1)×ascent`。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from src.app.services.structure.capture import DOM_JS

# 每个 case 都显式给宽高，避免 shrink-to-fit 让 rect/offset 比值失真。
_FIXTURE = """<!doctype html><html><head><meta charset="utf-8"><style>
  html, body { margin: 0; padding: 0; background: #ffffff; }
  .box { box-sizing: border-box; margin: 8px; width: 400px; padding: 6px;
         background: #f2f2f2; color: #111111; font-family: Arial, sans-serif;
         font-size: 16px; border: 2px solid #333333; border-radius: 8px;
         position: relative; }
  .txt { margin: 8px; width: 600px; background: #ffffff; color: #111111;
         font-family: Arial, sans-serif; position: relative; }
  #plain     { zoom: 1; }
  #z2        { zoom: 2; width: 200px; }
  #outer     { zoom: 1.5; width: 300px; }
  #inner     { zoom: 2; font-size: 10px; width: 100px; margin: 0; }
  #tr        { transform: scale(2); transform-origin: 0 0; }
  #trz       { zoom: 1.5; transform: scale(2); transform-origin: 0 0; }
  #pseudoZ   { zoom: 2; width: 120px; height: 40px; padding: 0; }
  #pseudoZ::after   { content: ""; position: absolute; left: 0; bottom: -1px;
                      width: 10px; height: 4px; background: #000000; }
  #pseudoTr  { width: 120px; height: 40px; padding: 0;
               transform: scale(2); transform-origin: 0 0; }
  #pseudoTr::after  { content: ""; position: absolute; left: 0; bottom: -1px;
                      width: 10px; height: 4px; background: #000000; }
  #pseudoTrz { zoom: 1.5; width: 120px; height: 40px; padding: 0;
               transform: scale(2); transform-origin: 0 0; }
  #pseudoTrz::after { content: ""; position: absolute; left: 0; bottom: -1px;
                      width: 10px; height: 4px; background: #000000; }
  #t16a { font-size: 16px; }
  #t16b { font-size: 16px; zoom: 2; }
  #t54a { font-size: 54px; }
  #t54b { font-size: 54px; zoom: 1.5541; }
</style></head><body>
  <div id="plain" class="box">Plain case</div>
  <div id="z2" class="box">Zoom two</div>
  <div id="outer" class="box"><div id="inner" class="box">Zoom nested</div></div>
  <div id="tr" class="box">Transform only</div>
  <div id="trz" class="box">Transform plus zoom</div>
  <div id="pseudoZ" class="box"></div>
  <div id="pseudoTr" class="box"></div>
  <div id="pseudoTrz" class="box"></div>
  <div id="t16a" class="txt">Baseline</div>
  <div id="t16b" class="txt">Baseline</div>
  <div id="t54a" class="txt">Model plaza</div>
  <div id="t54b" class="txt">Model plaza</div>
</body></html>"""

_GEOMETRY_JS = """
() => {
  const out = {};
  for (const id of document.querySelectorAll('[id]')) {
    const el = id;
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    out[el.id] = {
      computedZoom: cs.zoom,
      rawFontSize: cs.fontSize,
      transform: cs.transform,
      offsetW: el.offsetWidth,
      offsetH: el.offsetHeight,
      rectW: r.width,
      rectH: r.height,
    };
  }
  return out;
}
"""


def _px(value):
    return float(str(value).replace("px", ""))


@pytest.fixture(scope="module")
def probe():
    """单次启动 Chromium：真正的 `zoom` 语义只有浏览器能给，桩件测不出来。"""
    with tempfile.TemporaryDirectory() as tmp:
        html = Path(tmp) / "zoom.html"
        html.write_text(_FIXTURE, encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 1800})
                page.goto(html.resolve().as_uri(), wait_until="domcontentloaded")
                nodes = page.evaluate(DOM_JS)
                geometry = page.evaluate(_GEOMETRY_JS)
            finally:
                browser.close()
    records = {node["id"]: node for node in nodes if node.get("id")}
    return {"nodes": records, "geometry": geometry}


def _scale(probe, element_id):
    """浏览器实测的累计视觉尺度：rect 含 zoom+transform，offset 是布局盒。"""
    geo = probe["geometry"][element_id]
    return geo["rectW"] / geo["offsetW"]


# ── ① zoom==1 恒等 ──────────────────────────────────────────────────


def test_zoom_one_keeps_metrics_bit_identical(probe):
    """`zoom:1` 走 `scaleCssLen(..., 1)` 早退：字号/圆角/边框与 CSS 明文一致。"""
    geo = probe["geometry"]["plain"]
    assert geo["computedZoom"] == "1"
    node = probe["nodes"]["plain"]
    assert node["fontSize"] == "16px"
    assert node["borderRadius"] == "8px"
    assert node["borderWidth"] == "2px"
    assert node["lineHeight"] == "normal"


# ── ② 本层 zoom 覆盖字号/圆角/边框 ───────────────────────────────────


def test_own_zoom_scales_font_radius_and_border(probe):
    """`zoom:2`：16→32px 字号、8→16px 圆角、2→4px 边框（与 rect 比值一致）。"""
    node = probe["nodes"]["z2"]
    assert _scale(probe, "z2") == 2.0
    assert _px(node["fontSize"]) == 16 * 2
    assert _px(node["borderRadius"]) == 8 * 2
    assert _px(node["borderWidth"]) == 2 * 2


# ── ③ 祖先 zoom 累乘（不是 own，也不是双乘）───────────────────────────


def test_nested_zoom_multiplies_ancestor_scale(probe):
    """`zoom:1.5 > zoom:2` 的 10px 字 → 30px；layout 比值同样是 3。

    漏乘祖先得 20、own 与 currentCSSZoom 双乘得 90 —— 都过不了这一条。
    """
    geo = probe["geometry"]["inner"]
    assert geo["computedZoom"] == "2"          # computed 只报本层，累乘靠 Python/JS 递归
    assert _scale(probe, "inner") == 3.0
    node = probe["nodes"]["inner"]
    assert _px(node["fontSize"]) == 30
    assert _px(node["fontSize"]) == _px(geo["rawFontSize"]) * _scale(probe, "inner")


# ── ④ zoom 与 transform: scale 协同且各算一次 ────────────────────────


def test_transform_and_zoom_compose_without_double_count(probe):
    """`zoom:1.5 + transform: scale(2)`：视觉尺度 3，字号 16→48px。"""
    geo = probe["geometry"]["trz"]
    assert geo["computedZoom"] == "1.5"
    assert geo["transform"] == "matrix(2, 0, 0, 2, 0, 0)"   # transform 里不含 zoom
    assert _scale(probe, "trz") == 3.0
    node = probe["nodes"]["trz"]
    assert _px(node["fontSize"]) == 48
    assert _px(node["fontSize"]) == _px(geo["rawFontSize"]) * 3.0


def test_transform_alone_still_scales_with_zoom_neutral(probe):
    """纯 `transform: scale(2)` 页：`ownZoomOf` 必须回 1，不能把 2 记成两次。"""
    geo = probe["geometry"]["tr"]
    assert geo["computedZoom"] == "1"
    assert _scale(probe, "tr") == 2.0
    assert _px(probe["nodes"]["tr"]["fontSize"]) == 32


# ── ⑤ 伪元素只乘 zoom，不乘 transform ───────────────────────────────


def test_pseudo_decoration_scales_with_zoom(probe):
    """`zoom:2` 宿主上的 `::after`（10×4 + bottom:-1px）→ 20×8 且底边下移 2px。"""
    pseudo = probe["nodes"]["pseudoZ"]["pseudoAfter"]
    assert _px(pseudo["width"]) == 20
    assert _px(pseudo["height"]) == 8
    assert _px(pseudo["bottom"]) == -2


def test_pseudo_decoration_ignores_transform_scale(probe):
    """`transform: scale(2)` 不改布局盒：伪元素尺寸原样；叠加 `zoom:1.5` 只乘 1.5。"""
    plain_transform = probe["nodes"]["pseudoTr"]["pseudoAfter"]
    assert _px(plain_transform["width"]) == 10
    assert _px(plain_transform["height"]) == 4
    with_zoom = probe["nodes"]["pseudoTrz"]["pseudoAfter"]
    assert _px(with_zoom["width"]) == 15
    assert _px(with_zoom["height"]) == 6
    assert _px(with_zoom["bottom"]) == -1.5


# ── ⑥ 基线 ascent/descent 按 zoom 换算 ───────────────────────────────


def test_text_baseline_scales_and_lands_on_em_box(probe):
    """ascent/descent 按 zoom 换算，且 `y = 行框顶 + 已换算 ascent`。

    同一段 54px 文字，`zoom:1.5541` 那份的 ascent 恰是未缩放那份的 1.5541 倍；
    16px 的 `zoom:2` 同理是 2 倍。基线不换算会低 `(zoom−1)×ascent`（t10 标题 22px）。
    """
    base = probe["nodes"]["t54a"]["textBaseline"]
    zoomed = probe["nodes"]["t54b"]["textBaseline"]
    assert base["method"] == zoomed["method"] == "canvas-font-metrics"
    assert zoomed["ascent"] / base["ascent"] == pytest.approx(1.5541, rel=0.01)
    assert zoomed["descent"] / base["descent"] == pytest.approx(1.5541, rel=0.01)

    node = probe["nodes"]["t16b"]
    baseline = node["textBaseline"]
    assert _scale(probe, "t16b") == 2.0
    unscaled_ascent = probe["nodes"]["t16a"]["textBaseline"]["ascent"]
    assert baseline["ascent"] / unscaled_ascent == pytest.approx(2.0, rel=0.01)
    assert baseline["y"] == pytest.approx(
        node["textEmBox"][1] + baseline["ascent"], abs=0.6
    )
