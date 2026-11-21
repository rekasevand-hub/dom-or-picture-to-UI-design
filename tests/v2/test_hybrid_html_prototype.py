from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from hybrid_html_prototype import (  # noqa: E402
    _overlap_ratio,
    extract_html,
    normalise_html,
    text_coverage,
)


def test_extract_html_strips_fence_and_trims_to_document():
    raw = (
        "好的，这是页面：\n```html\n<!DOCTYPE html>\n<html><head></head>"
        "<body>hi</body></html>\n```\n希望有帮助"
    )
    html = extract_html(raw)
    assert html.startswith("<!DOCTYPE html>")
    assert html.endswith("</html>")
    assert "```" not in html
    assert "希望有帮助" not in html


def test_extract_html_drops_remote_resources():
    raw = (
        "<html><head>"
        '<link rel="stylesheet" href="https://cdn.example.com/t.css">'
        '<script src="https://cdn.example.com/x.js"></script>'
        "<style>body{}</style></head><body></body></html>"
    )
    html = extract_html(raw)
    assert "https://cdn.example.com" not in html
    assert "<style>body{}</style>" in html


def test_normalise_html_pins_canvas_and_background():
    html = normalise_html(
        "<html><head><style>body{background:#fff}</style></head><body>x</body></html>",
        1440,
        900,
        "#0d1117",
    )
    # 注入的规则必须在模型自己的 <style> **之后**，否则压不住它写的白底
    assert html.index("hybrid-canvas") > html.index("body{background:#fff}")
    assert "width:1440px" in html and "height:900px" in html
    assert "background:#0d1117" in html
    assert "overflow:hidden" in html


def test_normalise_html_without_head_still_lands_inside_document():
    html = normalise_html("<body><div>x</div></body>", 800, 600)
    assert html.index("hybrid-canvas") < html.index("<div>x</div>")


def test_text_coverage_counts_verbatim_ocr_strings():
    pack = {"ocr_texts": [{"text": "首页"}, {"text": "系统管理"}, {"text": "ab"}]}
    html = "<div>首页</div><div>系统管理</div><span>ab</span>"
    assert text_coverage(html, pack) == 1.0
    # 少一条就是 2/3——覆盖率是"逐条命中"的硬指标，不接受模糊匹配
    assert text_coverage("<div>首页</div><div>系统管理</div>", pack) == 0.667
    assert text_coverage("<div>首页</div>", pack) == 0.333


def test_text_coverage_is_one_when_pack_has_no_texts():
    assert text_coverage("<div>x</div>", {"ocr_texts": []}) == 1.0


def test_overlap_ratio_is_containment_not_iou():
    assert _overlap_ratio([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert _overlap_ratio([0, 0, 10, 10], [20, 20, 5, 5]) == 0.0
    # 小块被大块完全包含：按较小题集算，得到 1.0（这正是"素材被吞"的判据）
    assert _overlap_ratio([0, 0, 100, 100], [10, 10, 10, 10]) == 1.0
