from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

from src.app.services.som.direct_design import build_direct_design
from src.app.services.structure.capture import DOM_JS
from src.app.services.structure.text_model import build_text_model


def _style(**overrides) -> dict:
    value = {
        "fontSize": "16px",
        "fontWeight": "400",
        "fontStyle": "normal",
        "fontFamily": "sans-serif",
    }
    value.update(overrides)
    return value


def _node(index: int, **values) -> dict:
    node = {
        "tag": "div",
        "x": 0,
        "y": index * 30,
        "w": 600,
        "h": 30,
        "interactive": False,
    }
    node.update(values)
    return node


def test_build_text_model_normalizes_runs_roles_lines_and_inline_images() -> None:
    nodes = [
        _node(0, tag="body", w=800, h=600),
        _node(
            1,
            id="0",
            tag="p",
            pIdx=0,
            text="Before bold italic code link",
            richRuns=[
                {"kind": "text", "text": "Before ", "style": _style()},
                {
                    "kind": "text",
                    "text": "bold",
                    "style": _style(fontWeight="700"),
                },
                {"kind": "text", "text": " ", "style": _style()},
                {
                    "kind": "text",
                    "text": "italic",
                    "style": _style(fontStyle="italic"),
                },
                {"kind": "text", "text": " ", "style": _style()},
                {
                    "kind": "text",
                    "text": "code",
                    "style": _style(fontFamily="monospace"),
                },
                {
                    "kind": "text",
                    "text": " link",
                    "style": _style(textColor="#0055aa"),
                },
            ],
            textLines=[
                {"text": "Before bold italic", "box": [0, 0, 210, 24]},
                {"text": "code link", "box": [0, 24, 90, 24]},
            ],
            textBaseline={
                "y": 18,
                "ascent": 14,
                "descent": 4,
                "method": "canvas",
                "lineCount": 2,
            },
        ),
        _node(2, id="1", tag="strong", pIdx=1, text="bold", fontWeight="700"),
        _node(3, id="2", tag="em", pIdx=1, text="italic", fontStyle="italic"),
        _node(4, id="3", tag="code", pIdx=1, text="code", fontFamily="monospace"),
        _node(5, id="4", tag="span", pIdx=1, text="link", display="inline"),
        _node(
            6,
            id="button",
            tag="button",
            pIdx=0,
            text="Search",
            textRoleHint="button-label",
            interactive=True,
        ),
        _node(
            7,
            id="cjk",
            tag="p",
            pIdx=0,
            text="中文句子在第一行换行，第二行继续。",
            textEmLines=2,
            textEmBox=[0, 60, 280, 26],
            textBaseline={
                "y": 75,
                "ascent": 16,
                "descent": 5,
                "method": "canvas",
                "lineCount": 2,
            },
        ),
        _node(
            8,
            id="image-copy",
            tag="p",
            pIdx=0,
            text="Intro After",
            richRuns=[
                {"kind": "text", "text": "Intro ", "style": _style()},
                {
                    "kind": "inline-image",
                    "text": "",
                    "assetSrc": "https://example.test/hero.png",
                    "style": _style(),
                },
                {"kind": "text", "text": " After", "style": _style()},
            ],
        ),
    ]

    model = build_text_model(nodes)

    paragraph = model["blocks"]["text-0"]
    assert [run["text"] for run in paragraph["runs"]] == [
        "Before ",
        "bold",
        " ",
        "italic",
        " ",
        "code",
        " link",
    ]
    assert paragraph["runs"][1]["style"]["fontWeight"] == "700"
    assert model["inlineConsumed"] == ["1", "2", "3", "4"]
    assert model["blocks"]["text-1"]["role"] == "button-label"
    assert model["blocks"]["text-2"]["measuredLineCount"] >= 2
    assert model["blocks"]["text-3"]["runs"][1]["kind"] == "inline-image"
    assert paragraph["sourceIndex"] == 1
    assert paragraph["runs"][0]["sourceIndex"] == 1
    assert paragraph["measuredLines"][0]["text"] == "Before bold italic"
    assert model["blocks"]["text-2"]["measuredLines"] == []


class DomTextCaptureHintTests(unittest.TestCase):
    def test_capture_collects_lines_across_inline_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "wrapped-heading.html"
            fixture.write_text(
                """
                <!doctype html>
                <h1 id="heading" style="width:320px;font:48px/56px sans-serif;
                    text-align:center">
                  Where teams and
                  <span style="display:inline-block;width:48px;height:48px"></span>
                  agents together.
                </h1>
                """,
                encoding="utf-8",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 800, "height": 400})
                    page.goto(fixture.resolve().as_uri(), wait_until="domcontentloaded")
                    nodes = page.evaluate(DOM_JS)
                finally:
                    browser.close()

        heading = next(node for node in nodes if node.get("id") == "heading")
        assert heading["textEmLines"] >= 2
        assert len(heading["textLines"]) >= 2
        assert heading["textLines"][0]["text"]
        assert heading["textLines"][1]["text"]

    def test_capture_emits_semantic_hints_and_inline_image_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "text-hints.html"
            fixture.write_text(
                """
                <!doctype html>
                <h2 id="heading">Canonical heading</h2>
                <button id="button"><span id="button-label">Search</span></button>
                <ul>
                  <li id="item">First item</li>
                </ul>
                <p id="image-copy">Before <img alt="dot" width="12" height="12"
                  src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==">
                  after</p>
                """,
                encoding="utf-8",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 800, "height": 400})
                    page.goto(fixture.resolve().as_uri(), wait_until="domcontentloaded")
                    nodes = page.evaluate(DOM_JS)
                finally:
                    browser.close()

        by_id = {node.get("id"): node for node in nodes if node.get("id")}
        self.assertEqual(by_id["heading"]["textRoleHint"], "heading")
        self.assertEqual(by_id["button-label"]["textRoleHint"], "button-label")
        self.assertEqual(by_id["item"]["listMarker"], {"type": "unordered", "level": 1})
        self.assertTrue(by_id["image-copy"]["richRuns"][1]["kind"] == "inline-image")
        image = next(node for node in nodes if node.get("tag") == "img")
        self.assertTrue(image["inlineImageBoundary"])


def _text_design_fixture() -> tuple[dict, list[dict]]:
    dom_nodes = [
        _node(0, tag="body", w=320, h=180),
        _node(
            1,
            id="paragraph",
            tag="p",
            pIdx=0,
            text="Before bold italic",
            richRuns=[
                {"kind": "text", "text": "Before ", "style": _style()},
                {
                    "kind": "text",
                    "text": "bold",
                    "style": _style(fontWeight="700"),
                },
                {"kind": "text", "text": " italic", "style": _style()},
            ],
            textLines=[
                {"text": "Before bold", "box": [10, 10, 120, 24]},
                {"text": "italic", "box": [10, 34, 60, 24]},
            ],
            textEmLines=2,
            textBaseline={
                "y": 26,
                "ascent": 16,
                "descent": 5,
                "method": "canvas",
                "lineCount": 2,
            },
        ),
    ]
    som = {
        "image": "",
        "size": [320, 180],
        "containers": [],
        "elements": [
            {
                "id": 1,
                "bbox": [10, 10, 200, 48],
                "type": "text",
                "text": "Before bold italic",
                "domIndex": 1,
                "style": {
                    "textColor": "#111111",
                    "fontSize": 16,
                    "fontWeight": "400",
                    "fontFamily": "sans-serif",
                },
            }
        ],
        "provenance": {
            "route": "dom",
            "capture": {
                "viewport": {"width": 320, "height": 180},
                "canvas_size": [320, 180],
                "device_scale_factor": 1,
            },
        },
    }
    return som, dom_nodes


def test_text_model_design_fields_are_feature_flagged(monkeypatch):
    som, dom_nodes = _text_design_fixture()
    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "false")
    legacy = build_direct_design(som, dom_nodes=dom_nodes)
    legacy_text = next(item for item in legacy["elements"] if item["type"] == "text")
    assert "textModelId" not in legacy_text

    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "true")
    current = build_direct_design(som, dom_nodes=dom_nodes)
    text_elements = [item for item in current["elements"] if item["type"] == "text"]
    assert len(text_elements) == 1
    item = text_elements[0]
    assert item["textModelId"] == "text-0"
    assert item["paragraphRole"] == "paragraph"
    assert item["textRuns"][1]["text"] == "bold"
    assert item["measuredLines"][0]["text"] == "Before bold"


def test_text_model_is_enabled_by_default(monkeypatch):
    som, dom_nodes = _text_design_fixture()
    monkeypatch.delenv("DOM_TEXT_MODEL_V2", raising=False)

    design = build_direct_design(som, dom_nodes=dom_nodes)

    text = next(item for item in design["elements"] if item["type"] == "text")
    assert text["textModelId"] == "text-0"


def test_multiline_aggregate_box_does_not_become_one_measured_line(
    monkeypatch,
) -> None:
    dom_nodes = [
        _node(0, tag="body", w=900, h=260),
        _node(
            1,
            id="heading",
            tag="h1",
            pIdx=0,
            x=223,
            y=180,
            w=869,
            h=216,
            text="Where teams and agents together.",
            textBox=[223, 180, 869, 216],
            textEmBox=[348, 180, 745, 116],
            textEmLines=5,
            fontSize="96px",
            lineHeight="100px",
            textAlign="center",
        ),
    ]
    som = {
        "image": "",
        "size": [1440, 500],
        "containers": [],
        "elements": [
            {
                "id": 1,
                "bbox": [223, 180, 869, 216],
                "type": "text",
                "text": "Where teams and agents together.",
                "domIndex": 1,
                "style": {
                    "textColor": "#111111",
                    "fontSize": 96,
                    "fontWeight": "bold",
                    "fontFamily": "sans-serif",
                    "lineHeight": 100,
                    "textAlign": "center",
                },
            }
        ],
        "provenance": {
            "route": "dom",
            "capture": {
                "viewport": {"width": 1440, "height": 500},
                "canvas_size": [1440, 500],
                "device_scale_factor": 1,
            },
        },
    }
    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "true")

    design = build_direct_design(som, dom_nodes=dom_nodes)
    text = next(item for item in design["elements"] if item["type"] == "text")

    assert text["measuredLines"] == []
    assert text["measuredLineCount"] >= 2
    assert text["width"] == 869


def test_one_text_model_block_emits_one_text_element(monkeypatch) -> None:
    dom_nodes = [
        _node(0, tag="body", w=900, h=260),
        _node(
            1,
            id="heading",
            tag="h1",
            pIdx=0,
            x=223,
            y=180,
            w=869,
            h=216,
            text="Where teams and agents together.",
            textBox=[223, 180, 869, 216],
            textEmBox=[348, 180, 745, 116],
            textEmLines=2,
            fontSize="96px",
            lineHeight="100px",
        ),
    ]
    som = {
        "image": "",
        "size": [1440, 500],
        "containers": [],
        "elements": [
            {
                "id": 22,
                "bbox": [223, 180, 869, 216],
                "type": "text",
                "text": "Where teams and agents ",
                "source": "dom:h1",
                "domIndex": 1,
                "style": {
                    "textColor": "#111111",
                    "fontSize": 96,
                    "fontWeight": "bold",
                    "fontFamily": "sans-serif",
                    "lineHeight": 100,
                },
            },
            {
                "id": 23,
                "bbox": [815, 280, 402, 116],
                "type": "text",
                "text": " together.",
                "source": "dom:textrun",
                "domIndex": 1,
                "style": {
                    "textColor": "#111111",
                    "fontSize": 96,
                    "fontWeight": "bold",
                    "fontFamily": "sans-serif",
                    "lineHeight": 100,
                },
            },
        ],
        "provenance": {
            "route": "dom",
            "capture": {
                "viewport": {"width": 1440, "height": 500},
                "canvas_size": [1440, 500],
                "device_scale_factor": 1,
            },
        },
    }
    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "true")

    design = build_direct_design(som, dom_nodes=dom_nodes)
    texts = [item for item in design["elements"] if item["type"] == "text"]

    assert len(texts) == 1
    assert texts[0]["id"] == "22"
    assert texts[0]["text"] == "Where teams and agents together."


def test_measured_multiline_text_uses_longest_line_geometry(monkeypatch) -> None:
    dom_nodes = [
        _node(0, tag="body", w=1100, h=500),
        _node(
            1,
            id="heading",
            tag="h2",
            pIdx=0,
            x=432,
            y=2888,
            w=576,
            h=120,
            text="Add interactivity wherever you need it",
            clientWidth=576,
            clientHeight=120,
            textEmLines=2,
            textEmBox=[513, 2884, 413, 67],
            textLines=[
                {"text": "Add interactivity", "box": [513, 2884, 413, 67]},
                {"text": "wherever you need it", "box": [465, 2944, 510, 67]},
            ],
            fontSize="52px",
            lineHeight="59px",
            textAlign="center",
        ),
    ]
    som = {
        "image": "",
        "size": [1100, 500],
        "containers": [],
        "elements": [
            {
                "id": 131,
                "bbox": [432, 2888, 576, 120],
                "type": "text",
                "text": "Add interactivity wherever you need it",
                "domIndex": 1,
                "style": {
                    "textColor": "#23272f",
                    "fontSize": 52,
                    "fontWeight": "bold",
                    "fontFamily": "sans-serif",
                    "lineHeight": 59,
                    "textAlign": "center",
                },
            }
        ],
        "provenance": {
            "route": "dom",
            "capture": {
                "viewport": {"width": 1100, "height": 500},
                "canvas_size": [1100, 500],
                "device_scale_factor": 1,
            },
        },
    }
    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "true")

    design = build_direct_design(som, dom_nodes=dom_nodes)
    heading = next(item for item in design["elements"] if item["id"] == "131")

    assert heading["x"] == 432
    assert heading["y"] == 2884
    assert heading["width"] == 576
    assert heading["height"] == 127
    assert heading["lines"] == [
        "Add interactivity",
        "wherever you need it",
    ]


def test_partial_rich_text_line_box_is_not_used_as_full_width(
    monkeypatch,
) -> None:
    dom_nodes = [
        _node(0, tag="body", w=1100, h=500),
        _node(
            1,
            id="newsline",
            tag="p",
            pIdx=0,
            x=120,
            y=397,
            w=860,
            h=30,
            text="习近平同德国总统施泰因迈尔会谈 | 习近平会见瑞士联邦主席帕姆兰",
            richRuns=[
                {
                    "kind": "text",
                    "text": "习近平同德国总统施泰因迈尔会谈",
                    "style": _style(fontWeight="700"),
                },
                {"kind": "text", "text": " | ", "style": _style()},
                {
                    "kind": "text",
                    "text": "习近平会见瑞士联邦主席帕姆兰",
                    "style": _style(fontWeight="700"),
                },
            ],
            textEmLines=1,
            textEmBox=[390, 400, 17, 24],
            fontSize="18px",
            lineHeight="30px",
        ),
    ]
    som = {
        "image": "",
        "size": [1100, 500],
        "containers": [],
        "elements": [
            {
                "id": 113,
                "bbox": [120, 397, 860, 30],
                "type": "text",
                "text": "习近平同德国总统施泰因迈尔会谈 | 习近平会见瑞士联邦主席帕姆兰",
                "domIndex": 1,
                "style": {
                    "textColor": "#404040",
                    "fontSize": 18,
                    "fontWeight": "bold",
                    "fontFamily": "Microsoft YaHei",
                    "lineHeight": 30,
                },
            }
        ],
        "provenance": {
            "route": "dom",
            "capture": {
                "viewport": {"width": 1100, "height": 500},
                "canvas_size": [1100, 500],
                "device_scale_factor": 1,
            },
        },
    }
    monkeypatch.setenv("DOM_TEXT_MODEL_V2", "true")

    design = build_direct_design(som, dom_nodes=dom_nodes)
    line = next(item for item in design["elements"] if item["id"] == "113")

    assert line["x"] == 120
    assert line["y"] == 397
    assert line["width"] == 860
    assert line["measuredLines"] == []


def test_inline_chip_with_own_paint_is_not_swallowed() -> None:
    """父级只是 flex 列（text 只有半句）时，内联色块不能被当成 run 吞掉。

    Gmail 的绿色胶囊「19个新会话」与 `收件箱 50` 的计数都是这条规则的受害者：
    父级 text 里根本没有这几个字，吞并等于整段消失，色块只剩背景。
    """
    nodes = [
        _node(0, tag="body", w=800, h=200),
        _node(
            1,
            tag="span",
            pIdx=0,
            x=40,
            y=40,
            w=420,
            h=140,
            display="flex",
            text="推广",
            textBox=[40, 40, 70, 50],
            textEmBox=[40, 40, 70, 50],
            textEmLines=1,
        ),
        _node(
            2,
            tag="span",
            pIdx=1,
            x=40,
            y=90,
            w=420,
            h=44,
            bg="rgb(30, 142, 62)",
            color="rgb(255, 255, 255)",
            borderRadius="20px",
            text="19个新会话",
            textEmBox=[56, 92, 390, 40],
            textEmLines=1,
        ),
        _node(
            3,
            tag="span",
            pIdx=1,
            x=40,
            y=134,
            w=420,
            h=40,
            text="Figma - Speed up",
        ),
    ]
    model = build_text_model(nodes)
    assert model["inlineConsumedIndices"] == []

    blocks = {block["sourceIndex"]: block for block in model["blocks"].values()}
    assert blocks[1]["text"] == "推广"
    assert blocks[2]["text"] == "19个新会话"
    assert blocks[3]["text"] == "Figma - Speed up"


def test_inline_child_accounted_by_parent_text_is_consumed() -> None:
    """父级 text 里确实包含子节点那半句（富文本/展平的内联 span）→ 仍然吞并。"""
    nodes = [
        _node(0, tag="body", w=800, h=200),
        _node(
            1,
            tag="p",
            pIdx=0,
            x=40,
            y=40,
            w=600,
            h=40,
            text="跳至 页",
            textEmBox=[40, 40, 120, 40],
            textEmLines=1,
        ),
        _node(2, tag="strong", pIdx=1, x=110, y=40, w=30, h=40, text="页"),
        _node(3, tag="span", pIdx=1, x=200, y=40, w=30, h=40, text="其他"),
    ]
    model = build_text_model(nodes)
    assert model["inlineConsumedIndices"] == [2]
    blocks = {block["sourceIndex"]: block for block in model["blocks"].values()}
    assert blocks[1]["text"] == "跳至 页"
    # 父级没写到的那个 span 必须独立成块，否则那两个字就消失了
    assert blocks[3]["text"] == "其他"


class DomSvgEscapeTests(unittest.TestCase):
    def test_inline_svg_becomes_escape_candidate_with_zero_pad(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "svg-icons.html"
            fixture.write_text(
                """
                <!doctype html>
                <style>
                  body { margin: 0; background: #fff; }
                  .icon { width: 20px; height: 20px; color: #0b57d0; }
                  .icon svg { width: 20px; height: 20px; display: block; }
                </style>
                <svg width="0" height="0" style="position:absolute">
                  <defs>
                    <symbol id="ball" viewBox="0 0 24 24">
                      <circle cx="12" cy="12" r="9" fill="none"
                              stroke="currentColor" stroke-width="2"/>
                    </symbol>
                  </defs>
                </svg>
                <div class="icon" id="use-icon"><svg><use href="#ball"></use></svg></div>
                <div class="icon" id="inline-icon">
                  <svg viewBox="0 0 24 24">
                    <rect x="4" y="4" width="16" height="16" fill="currentColor"/>
                  </svg>
                </div>
                <div class="icon" id="defs-only"><svg><defs><rect width="8" height="8"/></defs></svg></div>
                <div class="icon" id="hidden"><svg style="display:none"><rect width="8" height="8"/></svg></div>
                """,
                encoding="utf-8",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 400, "height": 200})
                    page.goto(fixture.resolve().as_uri(), wait_until="domcontentloaded")
                    nodes = page.evaluate(DOM_JS)
                finally:
                    browser.close()

        escaped = {node.get("escape") for node in nodes if node.get("escape")}
        assert "inline-svg" in escaped
        svg_nodes = [node for node in nodes if node.get("escape") == "inline-svg"]
        # 两个真图标各算一块；只有 defs 的与 display:none 的不算
        assert len(svg_nodes) == 2
        for node in svg_nodes:
            assert node.get("escapePad") == 0
            assert node["w"] >= 6 and node["h"] >= 6
