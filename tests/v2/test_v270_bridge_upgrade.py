# -*- coding: utf-8 -*-
"""v2.7.0 插件桥接层一次性升级（路线 A）的确定性单测。

覆盖本轮六项硬债里**能在进程内判定**的部分：
1. `box-shadow` 的 `inset` 层不再被丢掉，非内阴影的字典逐字节不变（老产物零漂移）。
2. `text-shadow` 采进 `style.shadows`（与 `box-shadow` 同一套解析）。
3. 裁剪框（`clipsContent`）要带上容器自己的投影，否则内层阴影被自己切掉。
4. 不成帧的"画像素"容器仍作为父级成员、且 `paintDepth = 0`（背景先铺）——
   t10 2544px 顶栏被自己的底色盖死就是这条缺失；透明壳保持旧行为。
5. 行内 `<a>` 的字不再被 `textLines` 漏采（t9 公告区整行蓝链）。
6. 插件端行为由 `tests/bridge/test_v270_bridge_upgrade.js` 校验（本文件负责驱动）。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from src.app.services.rendering.adapter_base import paint_order
from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter
from src.app.services.rendering.layout_plan import build_layout_plan
from src.app.services.structure.capture import DOM_JS
from src.app.utils.style_utils import build_style, parse_box_shadow

# ── ① box-shadow：inset 保留、非 inset 不变 ──────────────────────────────


def test_inset_shadow_layers_are_kept_with_flag():
    shadows = parse_box_shadow(
        "inset 0px 0px 0px 1px rgba(255, 255, 255, 0.20), rgb(0, 0, 0) 0px 2px 4px 0px"
    )

    assert len(shadows) == 2
    assert shadows[0]["inset"] is True
    assert shadows[0]["blur"] == 0 and shadows[0]["spread"] == 1
    assert shadows[0]["alpha"] == pytest.approx(0.2)
    assert "inset" not in shadows[1]
    assert shadows[1]["dy"] == 2 and shadows[1]["blur"] == 4


def test_outset_shadow_dict_has_no_inset_key():
    """老产物逐字节不变：普通投影里不能多出 `inset: False`。"""
    shadows = parse_box_shadow("rgba(23, 26, 43, 0.11) 0px 2.48px 7.45px 0px")

    assert shadows == [
        {
            "dx": 0.0,
            "dy": 2.48,
            "blur": 7.45,
            "spread": 0.0,
            "color": "#171a2b",
            "alpha": 0.11,
        }
    ]


def test_text_shadow_lands_in_its_own_channel():
    """`text-shadow` 走 `textShadows`：与盒子投影分开，才不会被 `_text_paint_style` 剥掉。"""
    style = build_style(
        textShadow="-4px 0px 0px rgb(255, 216, 179)",
        color="rgb(255, 255, 255)",
        fontSize="14px",
    )

    assert "shadows" not in style
    assert style["textShadows"] == [
        {
            "dx": -4.0,
            "dy": 0.0,
            "blur": 0.0,
            "spread": 0.0,
            "color": "#ffd8b3",
            "alpha": 1.0,
        }
    ]


def test_box_and_text_shadow_are_kept_apart():
    style = build_style(
        boxShadow="rgba(0, 0, 0, 0.2) 0px 1px 2px 0px",
        textShadow="0px 0px 2px rgba(0, 0, 0, 0.5)",
    )

    assert len(style["shadows"]) == 1 and "inset" not in style["shadows"][0]
    assert style["shadows"][0]["dy"] == 1
    assert len(style["textShadows"]) == 1 and style["textShadows"][0]["blur"] == 2


# ── ② 裁剪框带投影 ──────────────────────────────────────────────────────


class _RecordingAdapter(FigmaBridgeAdapter):
    def __init__(self) -> None:
        super().__init__(bridge_url="ws://127.0.0.1:1/command")
        self.calls: list[tuple[str, dict]] = []

    def _send(self, action, params, *, request_id=None):  # noqa: ANN001
        self.calls.append((action, dict(params or {})))
        return "1:1"


def test_clip_frame_carries_container_shadows():
    adapter = _RecordingAdapter()
    shadow = {"dx": 0.0, "dy": 2.48, "blur": 7.45, "spread": 0.0,
              "color": "#171a2b", "alpha": 0.11}

    adapter.create_clip_frame((0, 0, 462, 346), "1:2", shadows=[shadow])

    action, params = adapter.calls[-1]
    assert action == "create_frame"
    assert params["clipsContent"] is True
    assert params["transparent"] is True
    assert params["shadows"] == [shadow]


def test_clip_frame_without_shadows_sends_old_payload():
    adapter = _RecordingAdapter()
    adapter.create_clip_frame((0, 0, 10, 10), None)

    _action, params = adapter.calls[-1]
    assert "shadows" not in params
    assert params["clipsContent"] is True


# ── ③ 画像素的容器先铺、透明壳不动 ─────────────────────────────────────


def _dom(tag, pidx, x, y, w, h, **extra):
    node = {"tag": tag, "pIdx": pidx, "x": x, "y": y, "w": w, "h": h}
    node.update(extra)
    return node


def _header_case(fill: str = "#1a1917"):
    """page(div, 白底) > header(fill) > div > 两个 span。

    header 自己画底、却只有 1 个成员（div 成了帧），所以它成不了帧；真实 t10 2544px
    的 `.site-header` 就是这个形状（1600px 因为多一条 1px 分隔线凑够两个成员才成帧）。
    """
    dom = [
        _dom("body", None, 0, 0, 1000, 800),
        _dom("div", 0, 0, 0, 1000, 800),
        _dom("header", 1, 0, 0, 1000, 80),
        _dom("div", 2, 10, 0, 980, 70),
        _dom("span", 3, 10, 10, 100, 20),
        _dom("span", 3, 200, 10, 100, 20),
    ]
    elements = [
        {"id": "P", "type": "container", "x": 0, "y": 0, "width": 1000,
         "height": 800, "text": "", "zIndex": 0, "domIndex": 1,
         "style": {"fillColor": "#ffffff"}},
        {"id": "H", "type": "container", "x": 0, "y": 0, "width": 1000,
         "height": 80, "text": "", "zIndex": 0, "domIndex": 2,
         "style": {"fillColor": fill}},
        {"id": "D", "type": "container", "x": 10, "y": 0, "width": 980,
         "height": 70, "text": "", "zIndex": 0, "domIndex": 3,
         "style": {"fillColor": "transparent"}},
        {"id": "T1", "type": "text", "x": 10, "y": 10, "width": 100, "height": 20,
         "text": "ACCTOKEN", "zIndex": 0, "domIndex": 4,
         "style": {"textColor": "#ffffff", "fontSize": 14}},
        {"id": "T2", "type": "text", "x": 200, "y": 10, "width": 100, "height": 20,
         "text": "模型广场", "zIndex": 0, "domIndex": 5,
         "style": {"textColor": "#ffffff", "fontSize": 14}},
    ]
    return elements, dom


def test_painted_container_paints_before_its_content():
    """容器自己画底、又只有 1 个成员：必须进父级成员表，且排在内容之前。

    反例（v2.7.0 第一版）：把它的 `paintDepth` 钉成 0 —— 会顶到页面白底之前，
    p5 整条顶栏反被白底盖掉（w15 −13.83）。所以这里只判笔序、明确不许改深度。
    """
    elements, dom = _header_case()
    build_layout_plan(elements, dom)

    header = next(el for el in elements if el["id"] == "H")
    page = next(el for el in elements if el["id"] == "P")
    assert "paintDepth" not in header
    assert [c.get("id") for c in (page.get("layoutChildren") or [])][0] == "H"

    order = [el["id"] for _index, el in paint_order(elements)]
    assert order.index("H") < order.index("D")
    assert order.index("H") < order.index("T1")
    assert order.index("H") < order.index("T2")


def test_transparent_wrapper_keeps_old_order():
    elements, dom = _header_case(fill="transparent")
    build_layout_plan(elements, dom)

    page = next(el for el in elements if el["id"] == "P")
    page_children = [c.get("id") for c in (page.get("layoutChildren") or [])]
    assert "H" not in page_children, "透明壳不该被当成成员（老产物逐字节不变）"


# ── ④ 行内 <a> 的字进 textLines ─────────────────────────────────────────

_INLINE_FIXTURE = """<!doctype html><html><head><meta charset="utf-8"><style>
  body { margin: 0; font: 14px/22px Arial, sans-serif; }
  #notice { width: 240px; }
  a { color: #2f6fed; }
</style></head><body>
  <div id="notice">公告 <a href="#a">Gavin Woolley</a><br>
  <a href="#b">Santa Tracker dashboard</a><br>
  <a href="#c">grafana.com/d/abc</a></div>
</body></html>"""


def test_text_lines_include_inline_link_runs():
    with tempfile.TemporaryDirectory() as tmp:
        fixture = Path(tmp) / "inline-links.html"
        fixture.write_text(_INLINE_FIXTURE, encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 400, "height": 300})
                page.goto(fixture.resolve().as_uri(), wait_until="domcontentloaded")
                nodes = page.evaluate(DOM_JS)
            finally:
                browser.close()

    notice = next(node for node in nodes if node.get("id") == "notice")
    lines = [line["text"] for line in (notice.get("textLines") or [])]

    assert len(lines) == 3, lines
    assert lines[0].startswith("公告")
    # 旧口径只读直接用文本节点：纯链接的这两行根本不会出现在 textLines 里。
    assert lines[1] == "Santa Tracker dashboard"
    assert lines[2] == "grafana.com/d/abc"


# ── ⑤ 插件端行为（node） ────────────────────────────────────────────────


def test_bridge_v270_plugin_behaviour():
    node = shutil.which("node")
    assert node is not None, "node is required for the Figma bridge behaviour test"
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "tests" / "bridge" / "test_v270_bridge_upgrade.js"

    result = subprocess.run(
        [node, str(script)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "v270 bridge upgrade materialized" in result.stdout
