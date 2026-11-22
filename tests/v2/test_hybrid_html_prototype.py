from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from hybrid_html_prototype import (  # noqa: E402
    ABSOLUTE_RATIO_MAX,
    RULER_PAD,
    TEXT_COVERAGE_MIN,
    _band_fields,
    _detect_table,
    _looks_like_input_box,
    _merge_badge_texts,
    _param_variants,
    _stream_call,
    build_block_hints,
    build_row_bands,
    build_ruler_image,
    clip_body,
    detect_card_badges,
    prompt_payload,
    _outline_texts,
    _overlap_ratio,
    _placement_label,
    _cluster_rows,
    apply_llm_overrides,
    extract_html,
    nav_expectations,
    normalise_html,
    prompt_payload,
    structure_gate,
    text_coverage,
)


# ── HTML 清洗 / 画布 ────────────────────────────────────────────────────────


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


def test_normalise_html_wraps_body_in_fixed_clip_box():
    """只写 overflow:hidden 压不住 scrollHeight——必须包一层定尺裁剪盒。"""
    html = normalise_html("<html><body><div style=\"height:5000px\">x</div></body></html>", 800, 600)
    assert 'id="hybrid-clip"' in html
    assert "width:800px;height:600px;overflow:hidden" in html
    # 裁剪盒必须在 body 里面、包住原内容
    assert html.index("<body>") < html.index('id="hybrid-clip"') < html.index("height:5000px")
    assert html.rindex("</div>") < html.rindex("</body>")


def test_clip_body_is_noop_without_body_tag():
    raw = "<div>fragment</div>"
    assert clip_body(raw, 100, 50) == raw


def test_structure_gate_flags_canvas_overflow():
    structure = _structure(3, 50, button=1)
    structure["scroll_width"] = 800
    structure["scroll_height"] = 2116
    gate = structure_gate(structure, coverage=0.95, canvas={"width": 800, "height": 1336})
    assert gate["ok"] is False
    assert "canvas-overflow" in gate["reasons"]
    assert gate["canvas_overflow"]["height"] == [1336, 2116]


# ── 文案覆盖率（v2：从 content_outline 还原，不再有 ocr_texts）───────────────


def _pack(*sections: dict) -> dict:
    return {"content_outline": list(sections)}


def test_text_coverage_counts_verbatim_strings_from_outline():
    pack = _pack(
        {"section": "导航", "role": "header", "items": ["首页 ｜ 系统管理"]},
        {"section": "散落", "role": "floating", "items": ["ab"]},
    )
    html = "<div>首页</div><div>系统管理</div><span>ab</span>"
    assert text_coverage(html, pack) == 1.0
    # 少一条就是 2/3——覆盖率是"逐条命中"的硬指标，不接受模糊匹配
    assert text_coverage("<div>首页</div><div>系统管理</div>", pack) == 0.667
    assert text_coverage("<div>首页</div>", pack) == 0.333


def test_text_coverage_counts_table_cells_and_card_grids():
    pack = _pack(
        {
            "section": "数据表格",
            "role": "table",
            "table": {"columns": ["#", "状态"], "rows": [["1", "SUCCESS"]]},
        },
        {"section": "卡片网格", "role": "card-grid", "columns": 2, "cards": [["标题甲"], ["标题乙"]]},
    )
    texts = _outline_texts(pack)
    assert {"状态", "SUCCESS", "标题甲", "标题乙"} <= set(texts)
    # 单字符（"#"、"1"）按噪声处理，不进分母——和 v1 的口径一致
    assert "#" not in texts and "1" not in texts
    assert text_coverage("<b>#</b><b>状态</b><b>1</b><b>SUCCESS</b><b>标题甲</b><b>标题乙</b>", pack) == 1.0


def test_text_coverage_is_one_when_pack_has_no_texts():
    assert text_coverage("<div>x</div>", {"content_outline": []}) == 1.0


# ── 结构门禁 ────────────────────────────────────────────────────────────────


def _structure(absolute: int, visible: int, **widgets) -> dict:
    return {
        "visible_elements": visible,
        "absolute_elements": absolute,
        "absolute_ratio": absolute / float(visible or 1),
        "flex_elements": 3,
        "grid_elements": 2,
        "widgets": {"button": 0, "input": 0, "textarea": 0, "select": 0, "table": 0, **widgets},
        "table_rows": 0,
    }


def test_structure_gate_accepts_reflowed_page():
    gate = structure_gate(_structure(6, 120, button=2, input=1, table=1), coverage=0.95)
    assert gate["ok"] is True
    assert gate["reasons"] == []
    assert gate["semantic_widgets"]["total"] == 4


def test_structure_gate_flags_absolute_div_ocean():
    gate = structure_gate(_structure(152, 152, button=0, input=0), coverage=0.95)
    assert gate["ok"] is False
    assert "absolute-ratio" in gate["reasons"]
    # 边界：刚好等于阈值不算退化（<= 才通过）
    edge = structure_gate(_structure(int(100 * ABSOLUTE_RATIO_MAX), 100), coverage=0.9)
    assert edge["ok"] is True


def test_structure_gate_flags_pasted_screenshot():
    gate = structure_gate(_structure(0, 4), coverage=TEXT_COVERAGE_MIN - 0.01)
    assert gate["ok"] is False
    assert "text-coverage" in gate["reasons"]


# ── 表格识别 ────────────────────────────────────────────────────────────────


def _table_items(rows: list[list[str]], *, xs=(100, 300, 520), top=200, step=44) -> list[dict]:
    items: list[dict] = []
    for index, row in enumerate(rows):
        y = top + index * step
        for column, text in enumerate(row):
            items.append({"text": text, "box": [xs[column], y, 90, 20]})
    return items


def test_detect_table_builds_header_and_rows():
    rows = [
        ["#", "执行时间", "状态"],
        ["1", "2026-11-01 03:30:00", "SUCCESS"],
        ["2", "2026-10-31 03:30:00", "SUCCESS"],
        ["3", "2026-10-30 03:30:00", "SUCCESS"],
    ]
    detected = _detect_table(_table_items(rows), (1920, 826))
    assert detected is not None
    table, consumed = detected
    assert table["columns"] == ["#", "执行时间", "状态"]
    assert table["rows"] == rows[1:]
    assert table["row_count"] == 3
    assert len(consumed) == 12


def test_detect_table_rejects_two_column_form_rows():
    """每行两格、行行如此，是「标签 | 取值」的表单，不是数据表。"""
    rows = [[f"字段{i}", f"取值{i}"] for i in range(5)]
    assert _detect_table(_table_items(rows, xs=(100, 300)), (1920, 826)) is None


def test_detect_table_rejects_misaligned_columns():
    rows = [[f"c{r}{c}" for c in range(3)] for r in range(4)]
    items = _table_items(rows)
    for item in items:  # 逐行把列往右推，列边界完全对不齐
        row_index = int((item["box"][1] - 200) / 44)
        item["box"][0] += row_index * 70
    assert _detect_table(items, (1920, 826)) is None


def test_detect_table_rejects_short_band():
    rows = [["#", "时间", "状态"], ["1", "t", "ok"]]
    assert _detect_table(_table_items(rows), (1920, 826)) is None


def test_cluster_rows_keeps_same_line_together_and_sorts_by_x():
    items = [
        {"text": "右", "box": [300, 100, 40, 20]},
        {"text": "左", "box": [100, 102, 40, 20]},
        {"text": "下", "box": [100, 160, 40, 20]},
    ]
    rows = _cluster_rows(items)
    assert [len(row["items"]) for row in rows] == [2, 1]
    assert [item["text"] for item in rows[0]["items"]] == ["左", "右"]


# ── 提示词里不许有坐标 ──────────────────────────────────────────────────────


def test_prompt_payload_carries_no_per_item_coordinates():
    pack = {
        "canvas": {"width": 800, "height": 600, "background": "#ffffff"},
        "macro_layout": {
            "sidebar": {"width": 220},
            "topbar": {"height": 60},
            "content": {"left": 220, "top": 60, "right": 800, "bottom": 600},
            "main_axis": "sidebar-left",
        },
        "content_outline": [
            {"section": "顶栏", "role": "header", "items": ["首页 ｜ 设置"]},
            {"section": "数据表格", "role": "table",
             "table": {"columns": ["#", "状态"], "rows": [["1", "OK"]]}},
        ],
        "assets": [{"path": "assets/crop_0.png", "width": 32, "height": 32, "placement": "左上角"}],
        # 内部字段（不该出现在 payload 里）
        "ocr_texts": [{"box": [10, 10, 20, 20], "text": "首页"}],
        "regions": [{"box": [0, 0, 800, 60]}],
    }
    payload = prompt_payload(pack)
    serialized = json.dumps(payload, ensure_ascii=False)
    assert set(payload) == {
        "canvas",
        "macro_layout",
        "row_bands",
        "block_hints",
        "content_outline",
        "assets",
    }
    # 四元数字数组是逐条坐标的指纹
    assert not re.search(
        r"\[\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\]",
        serialized,
    )
    assert "ocr_texts" not in serialized and "regions" not in serialized


def test_rules_forbid_absolute_layout_and_require_semantics():
    from hybrid_html_prototype import _rules_for

    rules = _rules_for(
        {"width": 1440, "height": 900, "background": "#0d1117"},
        {"sidebar": {"width": 232}, "topbar": {"height": 64}, "grid_columns": 2},
    )
    assert "display:flex" in rules and "display:grid" in rules and "<table>" in rules
    assert "position:absolute" in rules  # 是禁令，不是用法
    assert "严禁" in rules
    assert "232px" in rules and "64px" in rules
    assert "repeat(2" in rules
    # 画布/底色必须钉进规则
    assert "1440px" in rules and "900px" in rules and "#0d1117" in rules
    # 旧的"按 box 绝对定位"话术必须消失
    assert "ocr_texts" not in rules and "regions[i]" not in rules


def test_rules_without_sidebar_say_so():
    from hybrid_html_prototype import _rules_for

    rules = _rules_for({"width": 800, "height": 600, "background": "#fff"}, {"main_axis": "plain"})
    assert "本页没有侧栏" in rules


# ── 素材方位 ────────────────────────────────────────────────────────────────


def test_placement_label_is_nine_grid_chinese():
    canvas = (1000, 1000)
    assert _placement_label([0, 0, 50, 50], canvas) == "左上角"
    assert _placement_label([950, 0, 50, 50], canvas) == "右上角"
    assert _placement_label([0, 950, 50, 50], canvas) == "左下角"
    assert _placement_label([950, 950, 50, 50], canvas) == "右下角"
    assert _placement_label([475, 475, 50, 50], canvas) == "画布正中"
    assert _placement_label([460, 0, 50, 50], canvas) == "顶部居中"


# ── 模型切换参数 ────────────────────────────────────────────────────────────


@dataclass
class _Cfg:
    vision_model: str = "qwen3-vl-plus"
    vision_base_url: str = "https://dashscope.example/v1"
    vision_api_key: str | None = "default-key"


def test_apply_llm_overrides_swaps_model_and_base_url():
    cfg, info = apply_llm_overrides(
        _Cfg(), model="qwen3-vl-max", base_url="https://other.example/v1"
    )
    assert cfg.vision_model == "qwen3-vl-max"
    assert cfg.vision_base_url == "https://other.example/v1"
    assert info["model"] == "qwen3-vl-max"
    assert info["overrides"] == ["vision_base_url", "vision_model"]


def test_apply_llm_overrides_reads_key_from_named_env(monkeypatch):
    monkeypatch.setenv("HYBRID_TEST_KEY", "sk-secret-value")
    cfg, info = apply_llm_overrides(_Cfg(), api_key_env="HYBRID_TEST_KEY")
    assert cfg.vision_api_key == "sk-secret-value"
    assert info["api_key_env"] == "HYBRID_TEST_KEY"
    assert info["api_key_present"] is True
    assert info["key_source"] == "env:HYBRID_TEST_KEY"
    # 明文 Key 绝不能进可落盘的描述
    assert "sk-secret-value" not in json.dumps(info)


def test_apply_llm_overrides_falls_back_to_config_key(monkeypatch):
    monkeypatch.delenv("MISSING_KEY_ENV", raising=False)
    cfg, info = apply_llm_overrides(_Cfg(), api_key_env="MISSING_KEY_ENV")
    assert cfg.vision_api_key == "default-key"
    assert info["api_key_present"] is True
    assert info["key_source"] == "config"
    assert "default-key" not in json.dumps(info)


# ── 杂项 ────────────────────────────────────────────────────────────────────


def test_overlap_ratio_is_containment_not_iou():
    assert _overlap_ratio([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert _overlap_ratio([0, 0, 10, 10], [20, 20, 5, 5]) == 0.0
    # 小块被大块完全包含：按较小题集算，得到 1.0（这正是"素材被吞"的判据）
    assert _overlap_ratio([0, 0, 100, 100], [10, 10, 10, 10]) == 1.0


# ── v2.5：外置标尺 / 行带 / 块级几何 / 徽章 / 素材过滤 / 流式 ─────────────


def test_ruler_sheet_has_pad_bands_and_real_pixel_labels(tmp_path):
    import numpy as np

    image = np.full((300, 500, 3), 30, dtype=np.uint8)
    out = tmp_path / "ruler.png"
    info = build_ruler_image(image, out)
    assert out.is_file()
    assert info["pad"] == RULER_PAD
    assert info["width"] == 500 + RULER_PAD and info["height"] == 300 + RULER_PAD

    import cv2

    sheet = cv2.imread(str(out))
    # 顶部与左侧是浅色刻度带；画面本体保持原色（30,30,30 附近）
    assert sheet[5, 200].mean() > 200
    assert sheet[200, 5].mean() > 200
    assert abs(float(sheet[RULER_PAD + 10, RULER_PAD + 10].mean()) - 30.0) < 6
    # 刻度带里必须有深色刻度线
    assert (sheet[0:RULER_PAD, :].min() < 80)


def _row(text, box):
    return {"text": text, "box": box}


def test_row_bands_keeps_title_and_search_box_on_the_same_row():
    canvas = (1000, 600)
    containers = [
        {"bbox": [0, 0, 1000, 60], "role": "header"},
        {"bbox": [0, 300, 200, 80], "role": "card"},
        {"bbox": [800, 300, 200, 80], "role": "card"},
    ]
    texts = [
        _row("标题", [20, 100, 300, 40]),
        _row("副标题", [20, 160, 400, 24]),
        _row("搜索框", [700, 110, 260, 40]),
        _row("顶栏", [20, 20, 100, 24]),
    ]
    bands = build_row_bands(containers, texts, canvas)
    hero = next(band for band in bands if 100 <= band["y_range"][0] <= 120)
    assert len(hero["columns"]) == 2
    assert hero["layout"].startswith("flex-row")
    assert "标题" in hero["columns"][0]["texts"]
    assert "搜索框" in hero["columns"][1]["texts"]
    # 两张同规格卡片并排 → 同一条行带里两列 50%
    cards = next(band for band in bands if band["y_range"][0] == 300)
    assert [column["w_pct"] for column in cards["columns"]] == [20, 20]


def test_row_bands_does_not_chain_into_one_giant_band():
    canvas = (1000, 1000)
    containers = [{"bbox": [0, y, 200, 90], "role": "card"} for y in range(0, 900, 100)]
    texts = [_row(f"t{y}", [10, y + 10, 100, 20]) for y in range(0, 900, 100)]
    bands = build_row_bands(containers, texts, canvas)
    # 关键红线：不许把整页并成"一条巨带"；单带高度不超过画布 35%
    assert len(bands) >= 3
    assert all(band["band_height"] <= 1000 * 0.35 for band in bands)
    assert len(bands) < len(containers)


def test_band_fields_pairs_label_with_wide_control():
    columns = [
        {"w_pct": 10, "role": "text", "texts": ["名称"], "_left": 0, "_right": 60},
        {"w_pct": 30, "role": "card", "texts": [], "_left": 80, "_right": 320},
        {"w_pct": 10, "role": "text", "texts": ["状态"], "_left": 400, "_right": 460},
        {"w_pct": 30, "role": "card", "texts": [], "_left": 480, "_right": 720},
    ]
    fields = _band_fields(columns)
    assert fields == [
        {"label": "名称", "control_width": 240},
        {"label": "状态", "control_width": 240},
    ]


def test_block_hints_carry_scale_and_card_size_and_skip_labels():
    canvas = (1000, 800)
    cards = [[0, 100, 400, 300], [420, 100, 400, 300]]
    texts = [
        _row("正文", [10, 10, 100, 24]),
        _row("标题", [10, 50, 200, 48]),
        _row("说明", [10, 90, 100, 16]),
        _row("名称", [10, 130, 40, 20]),
        _row("复制", [10, 170, 60, 24]),
    ]
    bands = [{"fields": [{"label": "名称", "control_width": 200}]}]
    hints = build_block_hints(cards, texts, canvas, {"grid_columns": 2}, bands)
    assert hints["grid_columns"] == 2
    assert hints["card_width"] == 400 and hints["card_height"] == 300
    assert hints["card_gap"] == 20
    assert set(hints["type_scale"]) == {"caption", "body", "h2", "h1"}
    assert all(item["text"] != "名称" for item in hints["compact_controls"])


def test_badge_merges_fragments_and_marks_rotated():
    canvas = (1000, 800)
    card = [100, 100, 400, 300]
    texts = [
        _row("5.8", [420, 120, 50, 40]),
        _row("折", [430, 155, 24, 24]),
        _row("标题", [120, 140, 200, 30]),
    ]
    badges = detect_card_badges(card, texts, canvas)
    assert len(badges) == 1
    badge = badges[0]
    assert badge["text"] == "5.8折"
    assert badge["anchor"] == "top-right"
    assert badge["rotated"] is True
    assert badge["approx_size"][0] >= 50 and badge["approx_size"][1] >= 55


def test_badge_rejects_plural_text_that_is_not_a_badge():
    canvas = (1000, 800)
    card = [100, 100, 400, 300]
    texts = [_row("输出·峰时", [400, 130, 120, 26])]
    assert detect_card_badges(card, texts, canvas) == []


def test_merge_badge_texts_glues_short_suffixes():
    assert _merge_badge_texts([{"text": "8.8"}, {"text": "折"}]) == "8.8折"
    assert _merge_badge_texts([{"text": "SALE"}, {"text": "50%"}, {"text": "OFF"}]) == "SALE 50%OFF"


def test_input_box_filter_rejects_wide_rect_with_text():
    import numpy as np

    patch = np.full((40, 280, 3), 240, dtype=np.uint8)
    patch[18:26, 20:200] = 20  # 一段深色文字
    texts = [_row("2026-11-02 3:30:00", [20, 18, 180, 8])]
    assert _looks_like_input_box(patch, [0, 0, 280, 40], texts) is True
    # 图标：接近正方、框内没有文字
    icon = np.zeros((34, 34, 3), dtype=np.uint8)
    icon[5:30, 5:30] = 200
    assert _looks_like_input_box(icon, [0, 0, 34, 34], []) is False


def test_stream_call_concatenates_deltas_and_keeps_usage():
    class _Delta:
        def __init__(self, content, reasoning=None):
            self.content = content
            self.reasoning_content = reasoning

    class _Choice:
        def __init__(self, content=None, finish=None, reasoning=None):
            self.delta = _Delta(content, reasoning)
            self.finish_reason = finish

    class _Event:
        def __init__(self, choice=None, usage=None):
            self.choices = [choice] if choice else []
            self.usage = usage

    class _Client:
        class chat:  # noqa: N801 - 模拟 openai 结构
            class completions:  # noqa: N801
                @staticmethod
                def create(**kwargs):
                    assert kwargs["stream"] is True
                    return iter(
                        [
                            _Event(_Choice("<!DOCTYPE html>")),
                            _Event(_Choice("<html>")),
                            _Event(_Choice(None, "stop")),
                            _Event(usage=type("U", (), {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})()),
                        ]
                    )

    text, thinking, usage, finish, aborted = _stream_call(_Client(), {"stream": True})
    assert text == "<!DOCTYPE html><html>"
    assert thinking == ""
    assert aborted is False
    assert finish == "stop"
    assert usage.prompt_tokens == 7


def test_stream_call_keeps_reasoning_out_of_content():
    """推理模型把思考放在 `delta.reasoning_content` 时，正文只能拿到 content。"""

    class _Delta:
        def __init__(self, content=None, reasoning=None):
            self.content = content
            self.reasoning_content = reasoning

    class _Choice:
        def __init__(self, content=None, reasoning=None, finish=None):
            self.delta = _Delta(content, reasoning)
            self.finish_reason = finish

    class _Event:
        def __init__(self, **kwargs):
            self.choices = [kwargs["choice"]] if kwargs.get("choice") else []
            self.usage = kwargs.get("usage")

    class _Client:
        class chat:  # noqa: N801
            class completions:  # noqa: N801
                @staticmethod
                def create(**kwargs):
                    return iter(
                        [
                            _Event(choice=_Choice(reasoning="先看顶栏……")),
                            _Event(choice=_Choice(reasoning="再排卡片。")),
                            _Event(choice=_Choice(content="<div>x</div>")),
                            _Event(choice=_Choice(finish="stop")),
                        ]
                    )

    text, thinking, usage, finish, aborted = _stream_call(_Client(), {"stream": True})
    assert aborted is False
    assert text == "<div>x</div>"
    assert thinking == "先看顶栏……再排卡片。"
    assert finish == "stop"
    assert usage is None


def test_strip_think_removes_inline_and_unclosed_blocks():
    from hybrid_html_prototype import strip_think

    closed = "<think>思考</think><!DOCTYPE html><html></html>"
    body, cut = strip_think(closed)
    assert body == "<!DOCTYPE html><html></html>" and cut > 0

    # 截断：<think 没闭合，后面全是思考，正文为空
    body, cut = strip_think("<think>想到一半就断了")
    assert body == "" and cut == len("<think>想到一半就断了")

    # 只有闭合标签：上游吞掉了开头，闭合前都不算正文
    body, _ = strip_think("残留思考</think><html></html>")
    assert body == "<html></html>"

    # 没有 think 标签时原样返回，避免误伤正文
    assert strip_think("<html>ok</html>") == ("<html>ok</html>", 0)


def test_repair_css_units_skips_unitless_line_height():
    """`line-height:1.5` / `letter-spacing:1` 是合法写法，补 px 会把行盒压塌。"""
    from hybrid_html_prototype import repair_css_units

    html = (
        '<div style="left:424;top:133;width:240">'
        "<style>h1{line-height:1.1;letter-spacing:2;font-size:44;}</style>"
        "</div>"
    )
    fixed, count = repair_css_units(html)
    # 只有 left/top/width/font-size 该补 px（4 处）
    assert count == 4
    assert "left:424px" in fixed and "top:133px" in fixed and "width:240px" in fixed
    assert "font-size:44px" in fixed
    # 行高/字距保持无单位
    assert "line-height:1.1" in fixed and "line-height:1.1px" not in fixed
    assert "letter-spacing:2" in fixed and "letter-spacing:2px" not in fixed


def test_group_card_grids_emits_card_size_and_badge_boxes():
    """每个 card-grid 自带本组 card_size；徽章区域要能拿到 box（供 assets 剔除）。"""
    from hybrid_html_prototype import _group_card_grids

    canvas = (1000, 800)
    cards = [
        {
            "role": "card",
            "_box": [100, 200, 300, 400],
            "_sort": 200,
            "_band_y": 200,
            "items": ["模型 A", "5.8折"],
        },
        {
            "role": "card",
            "_box": [500, 200, 300, 400],
            "_sort": 200,
            "_band_y": 200,
            "items": ["模型 B"],
        },
    ]
    texts = [
        {"box": [330, 220, 30, 20], "text": "5.8"},
        {"box": [335, 245, 20, 18], "text": "折"},
        {"box": [110, 300, 60, 24], "text": "模型 A"},
    ]
    outline, columns, card_boxes, badge_boxes = _group_card_grids(cards, canvas, texts)
    assert columns == 2
    assert len(card_boxes) == 2
    assert outline[0]["card_size"] == [300, 400]
    assert badge_boxes, "徽章区域必须回传，否则 assets 剔不掉折扣章"
    assert all("_box" not in entry for entry in outline)
    assert all("_box" not in badge for card in outline[0]["cards"] for badge in card["badges"])


def test_block_hints_uses_per_grid_card_sizes_when_they_differ():
    from hybrid_html_prototype import build_block_hints

    texts = [{"box": [0, 0, 100, 20], "text": "x"}]
    cards = [[0, 0, 1000, 600], [0, 700, 1000, 80]]
    hints = build_block_hints(
        cards, texts, (1200, 900), {"grid_columns": 2}, None,
        card_sizes=[[1000, 600], [1000, 80]],
    )
    assert hints["card_sizes"] == [[1000, 80], [1000, 600]]
    # 尺寸不一致时绝不能再给一个全页中位数
    assert "card_height" not in hints and "card_width" not in hints

    # 只有一组规格时保留原来的全局值
    single = build_block_hints(cards[:1], texts, (1200, 900), {}, None, card_sizes=[[1000, 600]])
    assert single["card_height"] == 600


def test_sparse_glyph_rejects_button_arrow_but_keeps_solid_icon():
    import numpy as np

    from hybrid_html_prototype import _sparse_glyph

    # 白底上的细箭头：只有几个笔画像素
    arrow = np.full((28, 28, 3), 255, np.uint8)
    arrow[13:15, 8:20] = 40
    arrow[8:13, 14:16] = 40
    assert _sparse_glyph(arrow, [0, 0, 28, 28]) is True

    # 实心多彩图标：不该被当成碎片
    icon = np.zeros((24, 24, 3), np.uint8)
    icon[:, :12] = (40, 120, 220)
    icon[:, 12:] = (230, 80, 40)
    assert _sparse_glyph(icon, [0, 0, 24, 24]) is False

    # 大图不参与判定
    big = np.full((80, 80, 3), 255, np.uint8)
    assert _sparse_glyph(big, [0, 0, 80, 80]) is False


def test_text_coverage_ignores_currency_and_space_noise():
    """`¥/￥`、全角数字、多余空格都不该算漏字；真正的差异仍要算。"""
    pack = {
        "content_outline": [
            {"section": "s", "items": ["￥1.16 ￥2.00", "1017 新版：编程更强", "PC端"]}
        ]
    }
    html = '<div>¥1.16 ¥2.00</div><div>1017新版:编程更强</div><div>PC 端</div>'
    assert text_coverage(html, pack) == 1.0
    # 少一项就是少一项，不能因为归一化把该抓的也放过
    assert text_coverage("<div>¥1.16 ¥2.00</div>", pack) < 1.0


def test_nav_expectations_reads_header_sidebar_and_sidebar_rows():
    pack = {
        "canvas": {"width": 1920, "height": 826},
        "macro_layout": {"topbar": {"height": 61}, "sidebar": {"width": 281}},
        "content_outline": [
            {"role": "header", "items": ["FlexWeaver ｜ 自动备份 ｜ 刘治强"]},
            {"role": "sidebar", "items": ["输入关键字过滤菜单", "首页", "系统管理", "移动端"]},
        ],
    }
    texts = [
        {"box": [10, 10, 170, 17], "text": "TETUORUTO"},
        {"box": [33, 100, 142, 20], "text": "输入关键字过滤菜单"},
        {"box": [50, 176, 40, 22], "text": "首页"},
        {"box": [50, 224, 75, 24], "text": "系统管理"},
        {"box": [49, 274, 45, 26], "text": "d"},  # OCR 把 PC端 读成 d
        {"box": [49, 325, 59, 24], "text": "移动端"},
    ]
    nav = nav_expectations(pack, texts)
    assert nav["labels"] == ["自动备份", "刘治强", "首页", "系统管理", "移动端"]
    # 侧栏 4 行菜单（含被 OCR 读错的 `d`）——文案清单抓不到，只能靠行数
    assert nav["sidebar_rows"] == 4


def test_structure_gate_flags_nav_missing_and_label_overlap():
    structure = {
        "absolute_ratio": 0.0,
        "widgets": {"button": 1},
        "content_width": 1000,
        "content_height": 800,
        "body_text": "首页 系统管理 移动端 手动执行",
        "sidebar_text_count": 3,
        "label_overlaps": [
            {"text": "以auto用户身份执行", "tag": "button", "ratio": 0.72, "inter": 4200}
        ],
    }
    nav = {"labels": ["首页", "系统管理", "PC端", "移动端"], "sidebar_rows": 4}
    gate = structure_gate(
        structure, 0.95, {"width": 1000, "height": 800}, nav_expected=nav
    )
    assert gate["ok"] is False
    assert "nav-missing" in gate["reasons"]
    assert gate["nav_missing"] == ["PC端"]
    assert gate["nav_sidebar"] == {"expected": 4, "actual": 3}
    assert "label-overlap" in gate["reasons"]

    # 轻微压边只记 warning，不一票否决
    soft = dict(structure)
    soft["label_overlaps"] = [
        {"text": "x", "tag": "button", "ratio": 0.22, "inter": 240}
    ]
    gate_soft = structure_gate(
        soft, 0.95, {"width": 1000, "height": 800}, nav_expected={"labels": []}
    )
    assert gate_soft["ok"] is True
    assert "label-overlap" in gate_soft["warnings"]


def test_nav_sidebar_row_count_catches_ocr_blind_loss():
    """OCR 把 `PC端` 读成 `d` 时，文案清单齐了，但侧栏行数 3 < 4 仍要拦住。"""
    structure = {
        "absolute_ratio": 0.0,
        "widgets": {},
        "content_width": 1920,
        "content_height": 826,
        "body_text": "首页 系统管理 移动端",
        "sidebar_text_count": 3,
        "label_overlaps": [],
    }
    nav = {"labels": ["首页", "系统管理", "移动端"], "sidebar_rows": 4}
    gate = structure_gate(
        structure, 0.95, {"width": 1920, "height": 826}, nav_expected=nav
    )
    assert gate["ok"] is False
    assert "nav-missing" in gate["reasons"]


def test_param_variants_put_disable_thinking_first():
    variants = _param_variants(0, "", True)
    assert variants[0] == {"extra_body": {"thinking": {"type": "disabled"}}}
    assert variants[1] == {"extra_body": {"reasoning_effort": "none"}}
    assert variants[-1] == {}
    assert _param_variants(0, "", False) == [{}]


def test_prompt_mentions_double_ring_badge():
    from hybrid_html_prototype import ROUND1_RULES

    assert "box-shadow: inset 0 0 0 3px" in ROUND1_RULES
    assert "双框" in ROUND1_RULES


def test_stream_call_aborts_runaway_output():
    """正文超过 RUNAWAY_CHARS 立刻掐流并标记 aborted_runaway。"""
    from src.hybrid import core

    class _Delta:
        def __init__(self, content):
            self.content = content
            self.reasoning_content = None

    class _Choice:
        def __init__(self, content):
            self.delta = _Delta(content)
            self.finish_reason = None

    class _Event:
        def __init__(self, content):
            self.choices = [_Choice(content)]
            self.usage = None

    class _Client:
        class chat:  # noqa: N801
            class completions:  # noqa: N801
                @staticmethod
                def create(**kwargs):
                    chunk = "x" * 5000
                    # 12 个 chunk = 60000 字符，必中超限
                    return iter([_Event(chunk) for _ in range(12)])

    text, _thinking, _usage, finish, aborted = core._stream_call(_Client(), {"stream": True})
    assert aborted is True
    assert finish == "aborted_runaway"
    assert len(text) > core.RUNAWAY_CHARS
    assert len(text) <= core.RUNAWAY_CHARS + 5000


def test_generate_and_score_skips_render_when_truncated(monkeypatch, tmp_path):
    """finish_reason=length / aborted_runaway 的 attempt 不该进 Playwright。"""
    from src.hybrid import core

    def _fake_call(messages, cfg, **kwargs):
        return "x" * 100, {}, {
            "finish_reason": "length",
            "max_tokens": 10000,
            "aborted_runaway": False,
        }

    def _boom(*args, **kwargs):
        raise AssertionError("截断的 attempt 不应该调用 render_html")

    monkeypatch.setattr(core, "call_vision", _fake_call)
    monkeypatch.setattr(core, "render_html", _boom)
    entry = core._generate_and_score(
        [], tmp_path, 1, 800, 600, object(), label="r1a1"
    )
    assert entry["skipped_render"] is True
    assert entry["html"] is None
    assert entry["gate"]["ok"] is False
    assert entry["gate"]["reasons"] == ["output-truncated"]
    assert entry["usable"] is False


def test_sidebar_rows_pixel_counts_menu_bands():
    """像素兜底：4 条等距菜单带 → 4 行；不相等的提示语不算。"""
    import numpy as np

    from src.hybrid.core import sidebar_rows_pixel

    image = np.full((400, 300, 3), 240, np.uint8)
    image[:, :100] = 40  # 深色侧栏
    for y in (120, 170, 220, 270):  # 4 条等距"菜单"
        image[y : y + 20, 20:80] = 220
    macro = {"sidebar": {"width": 100}, "topbar": {"height": 60}}
    assert sidebar_rows_pixel(image, (300, 400), macro) == 4

    # 没有侧栏时返回 0
    assert sidebar_rows_pixel(image, (300, 400), {"sidebar": {"width": 0}}) == 0


def test_structure_gate_flags_bottom_clipped_rows():
    structure = {
        "absolute_ratio": 0.0,
        "widgets": {"table": 1},
        "content_width": 1000,
        "content_height": 800,  # scrollHeight 看不出被 overflow:hidden 吞掉的行
        "bottom_clipped": 3,
        "bottom_clipped_samples": [{"kind": "tr", "text": "5", "bottom": 860}],
        "label_overlaps": [],
    }
    gate = structure_gate(structure, 0.95, {"width": 1000, "height": 800})
    assert gate["ok"] is False
    assert "canvas-overflow" in gate["reasons"]
    assert gate["canvas_overflow"]["bottom_clipped"] == 3


def test_hybrid_presets_fast_and_quality():
    from src.hybrid.cli import PRESETS, resolve_options

    fast = resolve_options("fast")
    assert fast["disable_thinking"] is True
    # 10000 → 14000：密集页（58同城类）在 R1 正常写完前就被截断，见 v1.6 报告 §1.4
    assert fast["max_tokens"] == 14000
    assert fast["attempts"] == 3

    quality = resolve_options("quality")
    assert quality["disable_thinking"] is False
    assert quality["reasoning_effort"] == "low"
    assert quality["max_tokens"] == 32768
    assert quality["attempts"] == 2

    # 显式参数覆盖预设
    override = resolve_options("fast", max_tokens=4096, attempts=1)
    assert override["max_tokens"] == 4096 and override["attempts"] == 1
    # 没给预设、也没给参数时保持历史默认（不关思考、2 次）
    assert resolve_options("")["attempts"] == 2
    assert PRESETS["fast"]["label"]


def test_main_parser_accepts_hybrid_route_and_flags():
    from src.main import _build_parser

    args = _build_parser().parse_args(
        [
            "--image", "samples/base/marketplace.png",
            "--route", "hybrid",
            "--tool", "figma",
            "--hybrid-preset", "fast",
            "--generate-twice",
        ]
    )
    assert args.route == "hybrid"
    assert args.hybrid_preset == "fast"
    assert args.generate_twice is True


def test_hybrid_model_env_fallback_order(monkeypatch):
    """显式参数 → HYBRID_MODEL → VISION_MODEL → 配置默认（空）。"""
    from src.hybrid.cli import resolve_hybrid_model

    monkeypatch.delenv("HYBRID_MODEL", raising=False)
    monkeypatch.setenv("VISION_MODEL", "qwen3-vl-plus")
    assert resolve_hybrid_model("") == ("qwen3-vl-plus", "env:VISION_MODEL")

    monkeypatch.setenv("HYBRID_MODEL", "deepseek-v4.1-flash-economy")
    assert resolve_hybrid_model("") == (
        "deepseek-v4.1-flash-economy",
        "env:HYBRID_MODEL",
    )
    # 显式参数永远最高优先级
    assert resolve_hybrid_model("my-model") == ("my-model", "cli")

    monkeypatch.delenv("HYBRID_MODEL", raising=False)
    monkeypatch.delenv("VISION_MODEL", raising=False)
    assert resolve_hybrid_model("") == ("", "config")


def test_screen_name_is_per_page_and_stable():
    """画板名前缀必须按页区分：否则 replay 的"按前缀清旧画板"会误删别的页面。"""
    from pathlib import Path

    from src.hybrid.core import _screen_name

    assert _screen_name(Path("samples/base/marketplace.png")) == "Hybrid marketplace"
    assert _screen_name(Path("samples/base/fluxweaver.png")) == "Hybrid fluxweaver"
    # 稳定（不带时间戳）：同一页重跑替换自己那块，不同页互不影响
    assert _screen_name(Path("a/b/marketplace.png")) == _screen_name(
        Path("c/d/marketplace.png")
    )


def test_shell_mode_distinguishes_header_top_and_sidebar_full():
    import numpy as np

    from src.hybrid.core import _macro_layout

    image = np.full((700, 1000, 3), 255, np.uint8)

    header_top = [
        {"bbox": [0, 0, 1000, 60], "role": "header"},
        {"bbox": [0, 60, 200, 640], "role": "sidebar"},
    ]
    macro = _macro_layout(header_top, (1000, 700), image)
    assert macro["shell_mode"] == "header-top"
    assert macro["content"]["left"] == 0  # 顶栏横跨整幅时主区从 x=0 起

    sidebar_full = [
        {"bbox": [0, 0, 200, 700], "role": "sidebar"},
        {"bbox": [200, 0, 800, 60], "role": "header"},
    ]
    macro = _macro_layout(sidebar_full, (1000, 700), image)
    assert macro["shell_mode"] == "sidebar-full"
    assert macro["content"]["left"] == 200


def test_detect_empty_table_from_empty_state_and_host_container():
    from src.hybrid.core import _detect_empty_table

    texts = [{"box": [700, 900, 120, 30], "text": "暂无数据"}]
    containers = [{"bbox": [200, 820, 900, 300], "role": "table"}]
    detected = _detect_empty_table(texts, containers, (1200, 1300))
    assert detected is not None
    table, members = detected
    assert table["empty"] is True and table["rows"] == []
    assert table["region"] == [900, 300]
    assert members[0]["text"] == "暂无数据"
    # 没有空态文案时不乱判
    assert _detect_empty_table([{"box": [0, 0, 10, 10], "text": "x"}], containers, (1200, 1300)) is None


def test_nav_label_cleans_icon_noise_prefix_and_matches_suffix():
    from src.hybrid.core import _clean_nav_label, _nav_present

    assert _clean_nav_label("广配方管理") == "配方管理"
    assert _clean_nav_label("A报警管理") == "报警管理"
    assert _clean_nav_label("系统管理") == "系统管理"  # 正常四字词不动
    assert _clean_nav_label("模型广场") == "模型广场"
    # DOM 里只有干净文案时，带噪点前缀的清单项仍算命中
    assert _nav_present("广配方管理", "生产 配方管理 仓库管理") is True
    assert _nav_present("A报警管理", "报警管理") is True
    assert _nav_present("PC端", "首页 系统管理 移动端") is False


def test_pick_best_prefers_higher_score_over_minor_overflow():
    from src.hybrid.core import _pick_best

    soft = {
        "metrics": {"within30": 90.0},
        "gate": {"ok": False, "hard_reasons": [], "soft_reasons": ["canvas-overflow"], "warnings": []},
        "accepted": False,
    }
    clean = {
        "metrics": {"within30": 86.0},
        "gate": {"ok": True, "hard_reasons": [], "soft_reasons": [], "warnings": []},
        "accepted": False,
    }
    winner, passed = _pick_best([soft, clean])
    # 温和溢框不再无条件压倒 4 分更高的候选
    assert winner is soft and passed is True

    hard = {
        "metrics": {"within30": 95.0},
        "gate": {"ok": False, "hard_reasons": ["text-coverage"], "soft_reasons": [], "warnings": []},
        "accepted": False,
    }
    winner, _ = _pick_best([hard, clean])
    assert winner is clean


def test_resume_keeps_original_llm_metadata(monkeypatch, tmp_path):
    """--hybrid-reuse 补发只记 emit_llm，不覆盖首次生成的 llm 块。"""
    from src.hybrid import core

    (tmp_path / "grounding_pack.json").write_text(
        json.dumps({"canvas": {"width": 10, "height": 10}, "image": "x.png"}), encoding="utf-8"
    )
    (tmp_path / "hybrid_report.json").write_text(
        json.dumps(
            {
                "llm": {"model": "deepseek-v4.1-flash-economy", "model_source": "cli"},
                "composition": {"final_html": str(tmp_path / "final.html"), "rounds": []},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "final.html").write_text("<html></html>", encoding="utf-8")
    captured = {}

    def fake_emit(image_path, out_dir, pack, composition, result, emit, started, *, axure_twice=True):
        captured.update(result)
        return result

    monkeypatch.setattr(core, "_emit_phase", fake_emit)
    core.run_once(
        tmp_path / "x.png", tmp_path, rounds=1, emit=set(), cfg=object(),
        resume=True, llm_info={"model": "qwen3-vl-plus", "model_source": "env:VISION_MODEL"},
    )
    assert captured["llm"]["model"] == "deepseek-v4.1-flash-economy"
    assert captured["emit_llm"]["model"] == "qwen3-vl-plus"


def test_reasoning_effort_accepts_none_and_max():
    from hybrid_html_prototype import _parser

    parser = _parser()
    required = ["--image", "a.png", "--out", "b"]
    for value in ("none", "minimal", "low", "medium", "high", "max"):
        args = parser.parse_args(required + ["--reasoning-effort", value])
        assert args.reasoning_effort == value
    assert parser.parse_args(required).reasoning_effort == ""


def test_param_variants_prefers_body_then_extra_body_then_none():
    variants = _param_variants(256, "low")
    assert variants[0]["reasoning_effort"] == "low"
    assert variants[0]["extra_body"]["thinking_budget"] == 256
    assert variants[1]["extra_body"]["reasoning_effort"] == "low"
    assert variants[-1] == {}
    # 都没传时只留空变体，绝不往请求里塞字段
    assert _param_variants(0, "") == [{}]


def test_prompt_payload_includes_row_bands_and_hints():
    pack = {
        "canvas": {"width": 800, "height": 600},
        "macro_layout": {},
        "row_bands": [{"y_range": [0, 60], "columns": []}],
        "block_hints": {"grid_columns": 2},
        "content_outline": [],
        "assets": [],
    }
    payload = prompt_payload(pack)
    assert payload["row_bands"] and payload["block_hints"]
    assert not re.search(
        r"\[\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\]",
        json.dumps(payload, ensure_ascii=False),
    )


def test_outline_texts_understands_card_objects():
    pack = {
        "content_outline": [
            {
                "section": "卡片网格",
                "role": "card-grid",
                "cards": [
                    {"items": ["标题甲 ｜ 价格"], "badges": [{"text": "5.8折"}]},
                    {"items": ["标题乙"], "badges": []},
                ],
            }
        ]
    }
    texts = _outline_texts(pack)
    assert {"标题甲", "价格", "标题乙"} <= set(texts)
