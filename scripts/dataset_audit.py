#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""零 Token 数据集体检：分桶统计 + 路由分布 + 感知资产/异常切片汇总。

它不生成任何稿子，也不调模型 —— 只做三件确定性的事：

1. 把 `--source-dir`（默认 `datasets/pool/`，即"按业务分类攒图"的原始目录）
   增量扫进 `index.json`，新增图按 `sha256` 定桶，**老图归属一个字段都不改**；
2. 对每张图跑 `auto_router.extract_features()`，给出 `structured|media` 分布与
   路由倾向（同一张图永远同一个结论）；
3. 可选（`--perception`）抽若干张跑一遍感知，汇总切片数量与异常切片。

用法：:

    python scripts/dataset_audit.py --source-dir datasets/pool
    python scripts/dataset_audit.py --source-dir D:/攒图 --perception --limit 20
    python scripts/dataset_audit.py --source-dir datasets/pool --profile profiles/exp_tight_recrop.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.tuning import dataset as dataset_mod  # noqa: E402


def _style_of(path: str) -> str | None:
    """用路由特征判 `structured|media`（零 Token，0.3~0.8s/图）。"""
    from src.pipeline.auto_router import FEATURE_EDGE, extract_features

    features = extract_features(path)
    if features.get("error"):
        return None
    dense = (
        float(features.get("icon_density") or 0) >= 60.0
        or float(features.get("edge_density") or 0) >= 0.105
    )
    return "media" if dense else "structured"


def _route_of(path: str, profile) -> dict:
    from src.pipeline.auto_router import decide_route

    decision = decide_route(path, profile=profile)
    return {
        "route": decision.selected_route,
        "mode": decision.mode,
        "score": decision.score,
        "features": decision.features,
    }


def _perception_of(path: str, profile) -> dict:
    """跑一遍真值包，只取汇总数字（切片不落盘到临时目录之外）。"""
    import tempfile

    from src.hybrid import core

    with tempfile.TemporaryDirectory(prefix="tuning_audit_") as tmp:
        try:
            pack = core.build_grounding_pack(path, Path(tmp), profile=profile)
        except Exception as exc:  # noqa: BLE001 - 审计要能跑完整批，不因单图中断
            return {"error": "%s: %s" % (type(exc).__name__, exc)}
        assets = pack.get("assets") or []
        kinds: dict[str, int] = {}
        for asset in assets:
            key = str(asset.get("kind") or "asset")
            kinds[key] = kinds.get(key, 0) + 1
        meta = pack.get("meta") or {}
        return {
            "assets": len(assets),
            "kinds": kinds,
            "sections": int(meta.get("section_count") or 0),
            "tables": int(meta.get("table_count") or 0),
            "media": int(meta.get("media_asset_count") or 0),
            "canvas": (pack.get("canvas") or {}).get("width"),
            "unused_crops": 0,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="零 Token 数据集体检")
    parser.add_argument("--source-dir", default=str(Path("datasets") / "pool"))
    parser.add_argument("--index", default=str(Path("datasets") / "index.json"))
    parser.add_argument("--samples-root", default="samples")
    parser.add_argument("--profile", default="", help="调参档案（影响路由阈值）")
    parser.add_argument("--with-style", action="store_true", help="计算 structured|media")
    parser.add_argument("--perception", action="store_true", help="抽样跑感知，汇总切片")
    parser.add_argument("--limit", type=int, default=0, help="感知抽样上限（0=全部）")
    parser.add_argument("--dry-run", action="store_true", help="只扫不写 index.json")
    parser.add_argument("--out", default="", help="把报表写到这个 json")
    args = parser.parse_args(argv)

    profile = None
    if str(args.profile).strip():
        from src.tuning.profile import TuningProfile

        profile = TuningProfile.load(args.profile)
        print("[audit] profile=%s" % profile.name)

    index = dataset_mod.DatasetIndex.load(args.index)
    style_of = _style_of if args.with_style else None
    stats = index.sync(args.source_dir, style_of=style_of, dry_run=bool(args.dry_run))
    print(
        "[audit] scanned=%d added=%d kept=%d quarantined=%d%s"
        % (
            stats["scanned"],
            stats.get("added", 0),
            stats.get("kept", 0),
            stats.get("quarantined", 0),
            "（dry-run，未写盘）" if args.dry_run else "",
        )
    )

    summary = index.summary()
    print(
        "[audit] total=%d dev=%d blind=%d quarantined=%d"
        % (summary["total"], summary["dev"], summary["blind"], summary["quarantined"])
    )
    for category, count in summary["by_category"].items():
        print("[audit]   category %-28s %d" % (category, count))
    if args.with_style:
        for style, count in summary["by_style"].items():
            print("[audit]   style    %-28s %d" % (style, count))

    # ── 路由分布（零 Token）───────────────────────────────────────────
    routes: dict[str, int] = {}
    route_rows: list[dict] = []
    for sha, record in sorted(index.entries.items()):
        path = str(record.get("path") or "")
        if not Path(path).is_file():
            continue
        info = _route_of(path, profile)
        routes[info["route"]] = routes.get(info["route"], 0) + 1
        route_rows.append({"sha256": sha, **info})
    print("[audit] route 分布：" + (", ".join("%s=%d" % kv for kv in routes.items()) or "无"))

    # ── 感知抽样（可选）──────────────────────────────────────────────
    perception_rows: list[dict] = []
    if args.perception and route_rows:
        budget = int(args.limit) if args.limit and args.limit > 0 else len(route_rows)
        for row in route_rows[:budget]:
            record = index.entries.get(row["sha256"]) or {}
            path = str(record.get("path") or "")
            info = _perception_of(path, profile)
            perception_rows.append({"sha256": row["sha256"], "path": path, **info})
        ok = [r for r in perception_rows if not r.get("error")]
        total_assets = sum(int(r.get("assets") or 0) for r in ok)
        print(
            "[audit] perception 抽样 %d 张：切片合计 %d，均值 %.1f/页"
            % (len(ok), total_assets, (total_assets / len(ok)) if ok else 0)
        )
        kinds: dict[str, int] = {}
        for row in ok:
            for key, count in (row.get("kinds") or {}).items():
                kinds[key] = kinds.get(key, 0) + int(count)
        print("[audit]   kind 分布：" + (", ".join("%s=%d" % kv for kv in sorted(kinds.items())) or "无"))

    report = {
        "schema_version": dataset_mod.DATASET_SCHEMA_VERSION,
        "stats": stats,
        "index": summary,
        "regression": dataset_mod.resolve_regression(args.samples_root),
        "routes": routes,
        "route_rows": route_rows,
        "perception": perception_rows,
        "profile": profile.name if profile is not None else "default",
    }
    if str(args.out).strip():
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("[audit] 报表 → %s" % target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
