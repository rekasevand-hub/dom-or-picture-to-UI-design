# -*- coding: utf-8 -*-
"""v2.1 陌生页泛化加固：媒体切片 / 布局漂移 / 侧栏归属 / 渐变底板 / 断连自愈。

五条都只改确定性层，所以全部断言落在函数级（合成图 + 合成结构，不依赖真机）：
- `_looks_like_flat_panel`：平涂彩底横幅要滤掉，折线图/二维码/照片不能误杀；
- `_split_media_grooves`：多卡合并块沿竖直沟槽拆开、窄碎片丢弃，单张图表不动；
- `_sidebar_span_texts`：侧栏跨度内的菜单确定性归属，假侧栏（宽 >40%）不生效；
- `media_placement_issues` / `_pick_best`：宽高比错配与 `layout-drift` 都要扣分；
- `_duplicates_text_element` / `FigmaBatchAdapter._commit`：同框渐变底板不重复发射，
  断连（not-applied）重试一次、unknown 不重试。
"""

from __future__ import annotations

import numpy as np
import pytest

from src.app.services.rendering import figma_batch_adapter as batch
from src.app.services.rendering.figma_adapter import FigmaBridgeError
from src.app.services.som import direct_design
from src.hybrid import core


# ── 平涂横幅残片 ─────────────────────────────────────────────────────────


def _banner(height: int = 120, width: int = 260) -> np.ndarray:
    """绿底 + 白字条：p5 公告横幅的合成版（白字把绿底切成几段）。"""
    image = np.full((height, width, 3), 255, np.uint8)
    image[: int(height * 0.58)] = (32, 143, 58)
    for offset in range(0, width, 42):
        image[18:42, offset : offset + 26] = 255
    return image


def _chart(height: int = 200, width: int = 320) -> np.ndarray:
    """白底折线：整幅近白 + 一条细蓝线（不能当横幅滤掉）。"""
    image = np.full((height, width, 3), 250, np.uint8)
    xs = np.arange(width)
    ys = (height / 2 + 45 * np.sin(xs / 26.0)).astype(int)
    for x, y in zip(xs, ys):
        image[max(0, y - 1) : y + 2, x] = (40, 110, 220)
    return image


def _qr(size: int = 160, cell: int = 8) -> np.ndarray:
    """黑白模块：颜色极少但中性，不能判成"彩色横幅"。"""
    image = np.full((size, size, 3), 255, np.uint8)
    rng = np.random.default_rng(7)
    grid = rng.integers(0, 2, size=(size // cell, size // cell))
    for row in range(grid.shape[0]):
        for col in range(grid.shape[1]):
            if grid[row, col]:
                image[row * cell : (row + 1) * cell, col * cell : (col + 1) * cell] = 0
    return image


def test_flat_panel_detects_colour_banner() -> None:
    image = _banner()
    assert core._looks_like_flat_panel(image, [0, 0, image.shape[1], image.shape[0]])


def test_flat_panel_keeps_line_chart() -> None:
    image = _chart()
    assert not core._looks_like_flat_panel(image, [0, 0, image.shape[1], image.shape[0]])


def test_flat_panel_keeps_qr_code() -> None:
    image = _qr()
    assert not core._looks_like_flat_panel(image, [0, 0, image.shape[1], image.shape[0]])


def test_flat_panel_keeps_photo_noise() -> None:
    rng = np.random.default_rng(3)
    image = rng.integers(0, 255, size=(120, 160, 3), dtype=np.uint8)
    assert not core._looks_like_flat_panel(image, [0, 0, 160, 120])


# ── 竖直沟槽拆分 ─────────────────────────────────────────────────────────


def _three_panel(width: int = 900, height: int = 260) -> np.ndarray:
    """三段带纹理的"商品图" + 两条白沟槽，左段刻意做窄（应被丢弃）。"""
    rng = np.random.default_rng(11)
    image = np.full((height, width, 3), 248, np.uint8)
    panels = [(0, 140), (170, 470), (500, 900)]
    for left, right in panels:
        noise = rng.integers(0, 60, size=(height, right - left, 3), dtype=np.uint8)
        image[:, left:right] = np.clip(90 + noise, 0, 255)
    return image


def test_split_media_drops_narrow_edge_fragment() -> None:
    image = _three_panel()
    out = core._split_media_grooves(image, [[0, 0, image.shape[1], image.shape[0]]])
    assert len(out) == 2, out
    assert all(piece[2] >= 200 for piece in out), out
    # 切口落在沟槽中线：左件吃到 140+15，右件从 485 起
    assert [piece[0] for piece in out] == [155, 485]


def test_split_media_keeps_single_chart() -> None:
    """整幅图表：网格线让每一列都有墨迹，没有"零墨迹沟槽"，不许拆。"""
    height, width = 240, 520
    image = np.full((height, width, 3), 252, np.uint8)
    for x in range(0, width, 26):
        image[:, x] = (210, 210, 210)
    for y in range(0, height, 24):
        image[y, :] = (215, 215, 215)
    out = core._split_media_grooves(image, [[0, 0, width, height]])
    assert out == [[0, 0, width, height]]


def test_split_media_keeps_text_row_block() -> None:
    """文字行块：行间也零墨迹，但整块行覆盖不足 75%，不许拆。"""
    height, width = 200, 700
    image = np.full((height, width, 3), 255, np.uint8)
    for row_y in (20, 90, 160):
        for col in range(0, width - 40, 30):
            image[row_y : row_y + 22, col : col + 18] = 40
    out = core._split_media_grooves(image, [[0, 0, width, height]])
    assert out == [[0, 0, width, height]]


# ── 侧栏确定性归属 ───────────────────────────────────────────────────────


def _macro(side=300, top=80, shell="header-top"):
    macro = {"shell_mode": shell, "topbar": {"height": top}, "main_axis": "sidebar-left"}
    if side:
        macro["sidebar"] = {"width": side}
    return macro


def _t(x, y, w=120, h=30, text="菜单"):
    return {"box": [x, y, w, h], "text": text}


def test_sidebar_span_collects_all_rows_sorted() -> None:
    texts = [_t(40, 300), _t(40, 200), _t(40, 400), _t(40, 500)]
    out = core._sidebar_span_texts(texts, _macro(), (2544, 1336))
    assert [item["box"][1] for item in out] == [200, 300, 400, 500]


def test_sidebar_span_skips_topbar_and_content() -> None:
    texts = [
        _t(40, 20, text="品牌字标"),
        _t(900, 300, text="主区卡片"),
        _t(40, 300, text="菜单"),
        _t(40, 380, text="菜单"),
        _t(40, 460, text="菜单"),
        _t(40, 540, text="菜单"),
    ]
    out = core._sidebar_span_texts(texts, _macro(), (2544, 1336))
    assert [item["text"] for item in out] == ["菜单"] * 4


def test_sidebar_span_rejects_wide_fake_sidebar() -> None:
    """侧栏宽度超过画布 40% 是主区栅格列，不是导航列（p5 假侧栏）。"""
    texts = [_t(40, 300 + 80 * i) for i in range(6)]
    assert core._sidebar_span_texts(texts, _macro(side=1144), (2544, 1336)) == []


def test_sidebar_span_rejects_scattered_texts() -> None:
    texts = [_t(40, 200), _t(180, 380), _t(420, 560), _t(640, 760)]
    assert core._sidebar_span_texts(texts, _macro(), (2544, 1336)) == []


def test_inside_sidebar_span_requires_full_containment() -> None:
    macro = _macro()
    assert core._inside_sidebar_span([0, 90, 300, 600], macro, (2544, 1336))
    assert not core._inside_sidebar_span([100, 90, 400, 600], macro, (2544, 1336))


def test_nav_expectations_covers_full_sidebar() -> None:
    """侧栏 16 项要全进清单（旧上限 12 会把底部 5 项漏出 nav-missing 视野）。"""
    pack = {
        "canvas": {"width": 2544, "height": 1336},
        "macro_layout": _macro(side=390, top=102),
        "meta": {"sidebar_rows_pixel": 16},
        "content_outline": [
            {"section": "侧栏 1", "role": "sidebar", "items": [f"菜单{index}" for index in range(16)]}
        ],
    }
    nav = core.nav_expectations(pack, texts=[])
    assert len(nav["labels"]) == 16
    assert "菜单15" in nav["labels"]


# ── 宽高比错配 + 布局漂移扣分 ────────────────────────────────────────────


def test_media_aspect_mismatch_flagged() -> None:
    structure = {"media_images": [{"src": "assets/media_0.png", "box": [0, 0, 200, 200]}], "media_texts": []}
    targets = [{"path": "assets/media_0.png", "box": [0, 0, 240, 100]}]
    issues = core.media_placement_issues(structure, {"width": 1000, "height": 1000}, targets)
    assert "media-aspect" in (issues.get("kinds") or {})


def test_media_aspect_match_not_flagged() -> None:
    structure = {"media_images": [{"src": "assets/media_0.png", "box": [0, 0, 240, 100]}], "media_texts": []}
    targets = [{"path": "assets/media_0.png", "box": [0, 0, 240, 100]}]
    issues = core.media_placement_issues(structure, {"width": 1000, "height": 1000}, targets)
    assert "media-aspect" not in (issues.get("kinds") or {})


def test_layout_drift_is_soft_not_hard() -> None:
    assert "layout-drift" in core.SOFT_REASONS
    assert "layout-drift" not in core.HARD_REASONS


def _entry(w30, w15, soft=(), median=0.0, media=None):
    return {
        "gate": {
            "hard_reasons": [],
            "soft_reasons": list(soft),
            "warnings": list(soft),
            "anchors": {"median_err_px": median, "anchor_match_rate": 1.0, "offscreen_anchors": 0},
            "media_issues": media or {"count": 0, "kinds": {}},
        },
        "metrics": {"within30": w30, "within15": w15},
    }


def test_pick_best_prefers_entry_without_layout_drift() -> None:
    drifted = _entry(82.0, 79.0, soft=["layout-drift"], median=110.0)
    clean = _entry(81.5, 78.5)
    winner, _ = core._pick_best([drifted, clean])
    assert winner is clean


def test_pick_best_penalises_media_aspect() -> None:
    skewed = _entry(82.0, 79.0, media={"count": 1, "kinds": {"media-aspect": 1}})
    clean = _entry(81.6, 78.6)
    winner, _ = core._pick_best([skewed, clean])
    assert winner is clean


# ── 同框渐变底板去重 ────────────────────────────────────────────────────


def _text_element(dom_index, box):
    return {"type": "button", "text": "解锁文章", "domIndex": dom_index, "x": box[0], "y": box[1], "width": box[2], "height": box[3]}


def test_duplicate_gradient_same_dom_and_box_is_dropped() -> None:
    elements = [_text_element(43, (1475, 441, 368, 85))]
    assert direct_design._duplicates_text_element(elements, (1475, 441, 368, 85), 43)


def test_duplicate_gradient_other_dom_is_kept() -> None:
    elements = [_text_element(43, (1475, 441, 368, 85))]
    assert not direct_design._duplicates_text_element(elements, (1475, 441, 368, 85), 70)


def test_duplicate_gradient_different_box_is_kept() -> None:
    elements = [_text_element(43, (1475, 441, 368, 85))]
    assert not direct_design._duplicates_text_element(elements, (2141, 284, 346, 300), 43)


# ── 批处理断连自愈 ──────────────────────────────────────────────────────


class _Flaky(batch.FigmaBatchAdapter):
    """第一次发射抛断连，第二次成功；记录调用次数。"""

    def __init__(self, *args, code="PLUGIN_DISCONNECTED", outcome="not-applied", **kwargs):
        super().__init__(*args, **kwargs)
        self._ops = [{"id": "L1", "op": "create_frame", "params": {}}]
        self.calls = 0
        self.code = code
        self.outcome = outcome
        self.waited = 0

    def _emit_plan(self, *, retry=False):  # noqa: D401 - 测试替身
        self.calls += 1
        if self.calls == 1:
            raise FigmaBridgeError(
                "断连", code=self.code, outcome=self.outcome, request_id="r1"
            )

    def _wait_for_plugin(self, polls=20, interval=0.5):  # noqa: D401 - 不 sleep
        self.waited += 1
        return True


def test_commit_retries_once_on_not_applied_disconnect(monkeypatch) -> None:
    monkeypatch.setattr(batch.FigmaBatchAdapter, "disconnect", lambda self: None)
    adapter = _Flaky()
    adapter._commit()
    assert adapter.calls == 2, "not-applied 断连要重试一次"
    assert adapter.waited == 1


def test_commit_does_not_retry_when_outcome_unknown(monkeypatch) -> None:
    monkeypatch.setattr(batch.FigmaBatchAdapter, "disconnect", lambda self: None)
    adapter = _Flaky(outcome="unknown")
    with pytest.raises(FigmaBridgeError):
        adapter._commit()
    assert adapter.calls == 1, "unknown 可能已写进去一半，重发会产生两套节点"


def test_commit_gives_up_when_plugin_never_returns(monkeypatch) -> None:
    monkeypatch.setattr(batch.FigmaBatchAdapter, "disconnect", lambda self: None)
    adapter = _Flaky()
    monkeypatch.setattr(adapter, "_wait_for_plugin", lambda **kwargs: False)
    with pytest.raises(FigmaBridgeError):
        adapter._commit()
    assert adapter.calls == 1


def test_retryable_disconnect_ignores_other_codes() -> None:
    adapter = _Flaky(code="UNKNOWN")
    exc = FigmaBridgeError("x", code="PLUGIN_DISCONNECTED", outcome="not-applied", request_id="r")
    assert adapter._retryable_disconnect(exc)
    assert not adapter._retryable_disconnect(
        FigmaBridgeError("x", code="PLUGIN_DISCONNECTED", outcome="applied", request_id="r")
    )
    assert not adapter._retryable_disconnect(
        FigmaBridgeError("x", code="BRIDGE_EMPTY_RESPONSE", outcome="not-applied", request_id="r")
    )
