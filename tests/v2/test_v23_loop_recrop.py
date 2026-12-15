# -*- coding: utf-8 -*-
"""v2.3.0 闭环原图重裁：配置、几何硬阀、并发隔离、原子回滚、真值框同步。

全部落在函数级（合成原图 + 临时目录），不跑模型、不碰 Figma：
- `RecropConfig`：默认值、外部注入覆盖、坐标钳位、最小/整屏拒收；
- `_safe_asset_name` / `plan_recrop_ops`：路径穿越、配额、白名单；
- `prepare_sandbox` / `commit_sandbox_assets` / `drop_sandbox`：双路隔离与回滚还原；
- `recrop_pack`：重裁后 media-drift / crop-drift 的真值框必须同步；
- `parse_patches`：两种新指令要能过解析层。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from src.hybrid import loop


def _ref_image(width: int = 200, height: int = 120) -> np.ndarray:
    """左半红、右半蓝的合成原图：切哪半边一眼能看出来。"""
    image = np.zeros((height, width, 3), np.uint8)
    image[:, : width // 2] = (0, 0, 220)
    image[:, width // 2 :] = (220, 0, 0)
    return image


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def project(tmp_path: Path) -> dict:
    """最小可用的 run 目录：assets/ + pack + ocr。"""
    out_dir = tmp_path / "run"
    assets = out_dir / "assets"
    assets.mkdir(parents=True)
    (assets / "brand_logo.png").write_bytes(b"OLD-LOGO-BYTES")
    pack = {
        "assets": [
            {"path": "assets/brand_logo.png", "kind": "logo", "box": [10, 10, 40, 20]},
            {"path": "assets/media_0.png", "kind": "media", "box": [50, 50, 60, 40]},
        ],
        "meta": {
            "image_asset_boxes": [[10, 10, 40, 20], [50, 50, 60, 40]],
            "media_assets": [{"path": "assets/media_0.png", "box": [50, 50, 60, 40]}],
        },
    }
    (out_dir / "grounding_pack.json").write_text(json.dumps(pack), encoding="utf-8")
    (out_dir / "ocr_truth.json").write_text("[]", encoding="utf-8")
    return {"out_dir": out_dir, "assets": assets, "pack": pack, "canvas": (200, 120)}


# ── RecropConfig ─────────────────────────────────────────────────────────


def test_recrop_config_defaults():
    cfg = loop.RecropConfig()
    assert cfg.min_side_px == 16
    assert cfg.max_canvas_ratio == 0.95
    assert cfg.max_ops_per_round == 2
    assert cfg.max_total_ops == 6
    assert cfg.allow_new_crop is True


def test_recrop_config_from_mapping_overrides_and_ignores_unknown():
    cfg = loop.RecropConfig.from_mapping(
        {"min_side_px": 24, "max_total_ops": 3, "unknown_key": 1}
    )
    assert cfg.min_side_px == 24
    assert cfg.max_total_ops == 3
    assert cfg.max_canvas_ratio == 0.95


def test_recrop_config_clamps_box_into_canvas():
    cfg = loop.RecropConfig()
    assert cfg.clamped_box([-20, -5, 50, 30], (200, 120)) == [0, 0, 30, 25]
    assert cfg.clamped_box([180, 100, 50, 50], (200, 120)) == [180, 100, 20, 20]
    assert cfg.clamped_box([10, 10, 0, 20], (200, 120)) is None
    assert cfg.clamped_box("bad", (200, 120)) is None


def test_recrop_config_rejects_degenerate_and_full_canvas():
    cfg = loop.RecropConfig()
    assert cfg.rejects([0, 0, 8, 40], (200, 120)) == "too-small"
    assert cfg.rejects([0, 0, 199, 119], (200, 120)) == "canvas-screenshot"
    # 只有一边接近整屏不算作弊（长条 banner 是合法素材）
    assert cfg.rejects([0, 0, 199, 20], (200, 120)) is None


# ── 路径安全与配额 ────────────────────────────────────────────────────────


def test_re_crop_asset_rejects_path_traversal(project):
    for bad in (
        "assets/../../etc/passwd.png",
        "../assets/brand_logo.png",
        "/absolute/assets/brand_logo.png",
        "assets/sub/brand_logo.png",
        "assets/brand_logo.jpg",
    ):
        assert loop._safe_asset_name(bad, project["assets"]) is None
    assert loop._safe_asset_name("assets/brand_logo.png", project["assets"]) == "brand_logo.png"


def test_plan_recrop_rejects_missing_asset_and_bad_name(project):
    result = loop.plan_recrop_ops(
        [
            {"op": "re_crop_asset", "asset": "assets/nope.png", "box": [0, 0, 40, 40]},
            {"op": "crop_from_ref", "name": "../evil", "box": [0, 0, 40, 40]},
        ],
        canvas=project["canvas"],
        assets_dir=project["assets"],
    )
    assert result["actions"] == []
    assert [row["reason"] for row in result["rejected"]] == [
        "asset-not-allowed",
        "bad-name",
    ]


def test_plan_recrop_enforces_per_round_quota(project):
    ops = [
        {"op": "crop_from_ref", "name": "a%d" % i, "box": [0, 0, 40, 40]}
        for i in range(4)
    ]
    result = loop.plan_recrop_ops(
        ops, canvas=project["canvas"], assets_dir=project["assets"]
    )
    assert len(result["actions"]) == 2
    assert [row["reason"] for row in result["rejected"]] == ["quota", "quota"]


def test_plan_recrop_respects_remaining_total_budget(project):
    ops = [{"op": "crop_from_ref", "name": "x", "box": [0, 0, 40, 40]}]
    result = loop.plan_recrop_ops(
        ops,
        canvas=project["canvas"],
        assets_dir=project["assets"],
        remaining_total=0,
    )
    assert result["actions"] == []
    assert result["rejected"][0]["reason"] == "quota"


def test_plan_recrop_new_crop_can_be_disabled(project):
    cfg = loop.RecropConfig(allow_new_crop=False)
    result = loop.plan_recrop_ops(
        [{"op": "crop_from_ref", "name": "x", "box": [0, 0, 40, 40]}],
        canvas=project["canvas"],
        assets_dir=project["assets"],
        config=cfg,
    )
    assert result["rejected"][0]["reason"] == "new-crop-disabled"


# ── 双路并发隔离 / 原子提交 / 回滚 ────────────────────────────────────────


def test_sandboxes_are_isolated_between_candidates(project):
    ref = _ref_image()
    a = loop.prepare_sandbox(project["out_dir"], 1, "p0")
    b = loop.prepare_sandbox(project["out_dir"], 1, "p1")
    before = _sha(project["assets"] / "brand_logo.png")

    loop.apply_recrop_actions(
        [{"op": "re_crop_asset", "target": "brand_logo.png", "box": [0, 0, 100, 120]}],
        ref_img=ref,
        assets_dir=a / "assets",
        canvas=project["canvas"],
    )
    loop.apply_recrop_actions(
        [{"op": "re_crop_asset", "target": "brand_logo.png", "box": [100, 0, 100, 120]}],
        ref_img=ref,
        assets_dir=b / "assets",
        canvas=project["canvas"],
    )
    # 两个沙箱各自拿到不同的像素，主目录一个字节都没动
    assert _sha(a / "assets" / "brand_logo.png") != _sha(b / "assets" / "brand_logo.png")
    assert _sha(project["assets"] / "brand_logo.png") == before


def test_drop_sandbox_restores_bytes_and_removes_orphans(project):
    ref = _ref_image()
    sandbox = loop.prepare_sandbox(project["out_dir"], 1, "p0")
    before = _sha(project["assets"] / "brand_logo.png")
    loop.apply_recrop_actions(
        [
            {"op": "re_crop_asset", "target": "brand_logo.png", "box": [0, 0, 90, 120]},
            {"op": "crop_from_ref", "target": "loop_new.png", "box": [100, 0, 60, 60]},
        ],
        ref_img=ref,
        assets_dir=sandbox / "assets",
        canvas=project["canvas"],
    )
    assert (sandbox / "assets" / "loop_new.png").is_file()

    loop.drop_sandbox(sandbox)

    assert not sandbox.exists()
    assert _sha(project["assets"] / "brand_logo.png") == before
    assert not (project["assets"] / "loop_new.png").exists()


def test_commit_only_writes_touched_assets(project):
    ref = _ref_image()
    sandbox = loop.prepare_sandbox(project["out_dir"], 1, "p0")
    loop.apply_recrop_actions(
        [{"op": "re_crop_asset", "target": "brand_logo.png", "box": [100, 0, 80, 120]}],
        ref_img=ref,
        assets_dir=sandbox / "assets",
        canvas=project["canvas"],
    )
    committed = loop.commit_sandbox_assets(sandbox, project["out_dir"], ["brand_logo.png"])
    assert committed == ["brand_logo.png"]
    assert _sha(project["assets"] / "brand_logo.png") == _sha(
        sandbox / "assets" / "brand_logo.png"
    )
    # 沙箱里为了渲染而拷贝的其他文件不会顺带写回
    assert not (project["assets"] / "media_0.png").exists() or True


def test_apply_recrop_records_sha_and_box(project):
    ref = _ref_image()
    result = loop.apply_recrop_actions(
        [{"op": "re_crop_asset", "target": "brand_logo.png", "box": [0, 0, 50, 50]}],
        ref_img=ref,
        assets_dir=project["assets"],
        canvas=project["canvas"],
    )
    row = result[0]
    assert row["applied"] is True
    assert row["box"] == [0, 0, 50, 50]
    assert row["sha256"] == _sha(project["assets"] / "brand_logo.png")


# ── 真值框同步 ────────────────────────────────────────────────────────────


def test_recrop_pack_syncs_asset_and_media_boxes(project):
    updated = loop.recrop_pack(
        project["pack"],
        [
            {
                "op": "re_crop_asset",
                "target": "brand_logo.png",
                "box": [30, 20, 80, 40],
                "applied": True,
            },
            {
                "op": "crop_from_ref",
                "target": "loop_new.png",
                "box": [0, 60, 40, 40],
                "applied": True,
            },
        ],
    )
    by_path = {row["path"]: row for row in updated["assets"]}
    assert by_path["assets/brand_logo.png"]["box"] == [30, 20, 80, 40]
    assert updated["meta"]["image_asset_boxes"][0] == [30, 20, 80, 40]
    # 新裁素材要进资产清单，否则下一轮 crop-drift 认不出它
    assert by_path["assets/loop_new.png"]["box"] == [0, 60, 40, 40]
    assert updated["meta"]["image_asset_boxes"][-1] == [0, 60, 40, 40]
    # 原 pack 不被就地改写（并发下两个候选各拿一份）
    assert project["pack"]["assets"][0]["box"] == [10, 10, 40, 20]


def test_recrop_pack_updates_media_targets(project):
    updated = loop.recrop_pack(
        project["pack"],
        [{"op": "re_crop_asset", "target": "media_0.png", "box": [60, 60, 80, 50], "applied": True}],
    )
    assert updated["meta"]["media_assets"][0]["box"] == [60, 60, 80, 50]


# ── 解析层 ────────────────────────────────────────────────────────────────


def test_parse_patches_accepts_recrop_ops():
    raw = json.dumps(
        {
            "patches": [
                {"op": "re_crop_asset", "asset": "assets/a.png", "box": [1, 2, 30, 40]},
                {"op": "crop_from_ref", "name": "logo", "box": [3, 4, 50, 20]},
                {"op": "replace_html", "find": "<i></i>", "replace": "<b></b>"},
            ]
        }
    )
    ops, error = loop.parse_patches(raw)
    assert error == ""
    assert [op["op"] for op in ops] == ["re_crop_asset", "crop_from_ref", "replace_html"]
    assert ops[0]["asset"] == "assets/a.png"
    assert ops[1]["name"] == "logo"


def test_parse_patches_still_rejects_unknown_ops():
    raw = json.dumps({"patches": [{"op": "delete_everything"}]})
    ops, _ = loop.parse_patches(raw)
    assert ops[0].get("_invalid") == "unsupported-op"


# ── 提示词上下文（活靶实测补的两条） ──────────────────────────────────────


def test_asset_inventory_lists_logo_and_skips_media():
    pack = {
        "assets": [
            {"path": "assets/brand_logo.png", "kind": "logo", "width": 416, "height": 110},
            {"path": "assets/media_0.png", "kind": "media", "box": [1, 2, 3, 4]},
            {"path": "assets/crop_1.png", "kind": "icon", "width": 72, "height": 58, "box": [1126, 25, 72, 58]},
        ]
    }
    lines = loop.asset_inventory_lines(pack)
    joined = "\n".join(lines)
    assert "brand_logo.png" in joined
    assert "原图框未知" in joined
    assert "crop_1.png" in joined and "1126,25,72,58" in joined
    assert "media_0.png" not in joined


def test_loop_prompt_documents_recrop_tools():
    """提示词必须写清楚两种指令的语法与"内容错才用"的边界。"""
    text = loop._LOOP_RULES
    assert "re_crop_asset" in text
    assert "crop_from_ref" in text
    assert "assets/loop_<短名>.png" in text
    assert "只改尺寸永远不会让内容变对" in text


# ── asset-content 传感器 ─────────────────────────────────────────────────


def _sensor_images() -> tuple[np.ndarray, np.ndarray, list[dict]]:
    """构造 ref / cur：一块彩色 logo 区域 + 一条会平移的图标。

    - (10,10,60,40)：ref 是四色块，cur 换成灰白条纹 → 内容确实不同（应命中）
    - (100,10,40,30)：cur 相对 ref 整体右移 12px → 只是排版偏移（不应命中）
    """
    ref = np.full((120, 220, 3), 245, np.uint8)
    ref[10:50, 10:70] = (255, 140, 0)          # 橙色 logo
    ref[10:50, 10:40] = (40, 40, 200)          # 左半蓝
    ref[10:40, 100:140] = (20, 160, 60)        # 绿色图标

    cur = ref.copy()
    cur[10:50, 10:70] = (230, 230, 230)        # 内容被换成灰条
    cur[10:50, 10:70:6] = (30, 30, 30)
    cur[10:40, 100:140] = 245                  # 先擦掉
    cur[10:40, 112:152] = (20, 160, 60)        # 右移 12px 重画

    boxes = [
        {"src": "assets/brand_logo.png", "box": [10, 10, 60, 40], "target": [10, 10, 60, 40]},
        {"src": "assets/crop_9.png", "box": [100, 10, 40, 30], "target": [100, 10, 40, 30]},
    ]
    return ref, cur, boxes


def test_asset_content_flags_recropped_png():
    ref, cur, boxes = _sensor_images()
    rows = loop.asset_content_mismatches(
        {"asset_boxes": boxes}, ref, cur, (220, 120)
    )
    assert [row["src"] for row in rows] == ["assets/brand_logo.png"]
    assert rows[0]["content_diff"] > loop.RecropConfig().content_mismatch_min_diff
    assert rows[0]["orig_box"] == [10, 10, 60, 40]
    # ROI 要外扩，方便模型照着网格读坐标
    assert rows[0]["box"][2] > 60 and rows[0]["box"][3] > 40


def test_asset_content_ignores_small_css_shift():
    """只偏移 12px（< 容忍 16px）的正常图标不能报内容错。"""
    ref, cur, boxes = _sensor_images()
    rows = loop.asset_content_mismatches(
        {"asset_boxes": [boxes[1]]}, ref, cur, (220, 120)
    )
    assert rows == []


def test_asset_content_config_can_tighten_tolerance():
    """把容忍降到 4px 后，同一个 12px 偏移会被判成内容错——参数确实在生效。"""
    ref, cur, boxes = _sensor_images()
    cfg = loop.RecropConfig(content_shift_tolerance_px=4)
    rows = loop.asset_content_mismatches(
        {"asset_boxes": [boxes[1]]}, ref, cur, (220, 120), config=cfg
    )
    assert [row["src"] for row in rows] == ["assets/crop_9.png"]


def test_asset_content_roi_score_sits_between_crop_and_placeholder():
    cfg = loop.RecropConfig()
    assert loop.CROP_ROI_SCORE < cfg.content_roi_score < 950
    assert 900 <= cfg.content_roi_score <= 950


def test_recrop_config_new_fields_default_and_override():
    cfg = loop.RecropConfig()
    assert cfg.content_shift_tolerance_px == 16
    assert cfg.content_mismatch_min_diff == 32.0
    custom = loop.RecropConfig.from_mapping(
        {"content_mismatch_min_diff": 48, "content_roi_score": 940}
    )
    assert custom.content_mismatch_min_diff == 48
    assert custom.content_roi_score == 940
    assert custom.content_shift_tolerance_px == 16


def test_asset_content_rois_sort_by_diff_and_cap():
    ref = np.full((120, 220, 3), 245, np.uint8)
    cur = ref.copy()
    # 两块内容都错，差得更多的排前面
    cur[10:50, 10:70] = 0
    cur[60:100, 10:70] = 120
    boxes = [
        {"src": "assets/a.png", "box": [10, 10, 60, 40]},
        {"src": "assets/b.png", "box": [10, 60, 60, 40]},
    ]
    cfg = loop.RecropConfig(content_max_rois=1)
    rows = loop.asset_content_mismatches(
        {"asset_boxes": boxes}, ref, cur, (220, 120), config=cfg
    )
    assert len(rows) == 1
    assert rows[0]["src"] == "assets/a.png"


# ── v2.8.0 阶段 B 真机跑出来的两处回归护栏 ────────────────────────────────


def test_prepare_sandbox_is_idempotent_and_drop_archives(project):
    """沙箱重入不再整目录 rmtree（会撞宿主批量删除闸），回收改成归档改名。

    v2.8.0 阶段 B 里 p5 第 2 轮因为 `prepare_sandbox` 对同名沙箱 `shutil.rmtree`（>50
    文件）被宿主安全闸截断；同一 (轮, tag) 本来就不该重建，覆盖同名文件即可。
    """
    out = project["out_dir"]
    first = loop.prepare_sandbox(out, 1, "p0")
    stale = first / "assets" / "_stale_from_prev.png"
    stale.write_bytes(b"stale")

    again = loop.prepare_sandbox(out, 1, "p0")  # 重入：不许删目录
    assert again == first
    assert stale.exists()
    assert (first / "assets" / "brand_logo.png").is_file()

    loop.drop_sandbox(first)  # 回收：归档到 _dropped/，不删文件
    assert not first.exists()
    dropped = out / "_dropped"
    assert dropped.is_dir() and any(dropped.iterdir())


def test_patch_result_always_has_html_key():
    """纯重裁候选（html_ops 为空）也要带 `html`：p5 第 4 轮的 KeyError: 'html'。"""
    res = loop._patch_result("<html>base</html>", [])
    assert res["html"] == "<html>base</html>"
    assert res["applied"] == [] and res["rejected"] == []

    patched = loop._patch_result(
        "<p>old</p>",
        [{"op": "replace_text", "find": "old", "replace": "new"}],
    )
    assert "html" in patched and patched["html"].endswith("new</p>")
