#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""零 Token 离线重放 + 有界寻优：`Dev` 上搜、`Regression` 守、`Blind` 上打分。

三库严格隔离，全部发生在本地，不调模型、不开浏览器：

- **Dev**：`--corpus` 扫到的页面里，`sha256` 落进 dev 桶的那些。搜索**只**看这里。
- **Regression**：七页冻结 + OOD 三页（或 `--regression` 指定的目录）。候选让它掉分
  超过 `GUARD_TOLERANCE` 就丢弃。
- **Blind**：`sha256` 落进 blind 桶的那些。**只在最后打分**，一次都不参与选参。

典型用法：:

    # 只体检（干跑）：不搜，只输出三库分离报表
    python scripts/tune_replay.py --corpus output/_v22_stability --dry-run

    # 在 gate/loop 两层上搜 2 圈
    python scripts/tune_replay.py --corpus output/_v22_stability --layers gate,loop --rounds 2

    # 带上负反馈权重
    python scripts/tune_replay.py --corpus output/_v22_stability --feedback datasets/user-feedback/feedback.jsonl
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
from src.tuning import replay as replay_mod  # noqa: E402
from src.tuning import search as search_mod  # noqa: E402
from src.tuning.profile import TuningProfile  # noqa: E402

#: 目录名里出现这些字样就归进回归锚点（不参与 dev/blind 分桶）。
REGRESSION_HINTS = tuple(dataset_mod.REGRESSION_REDLINE) + tuple(dataset_mod.REGRESSION_OOD)


def find_pages(roots: list[str]) -> list[Path]:
    """在给定根目录下找所有含 `hybrid_report.json` 的目录。"""
    found: list[Path] = []
    for raw in roots:
        root = Path(raw)
        if not root.exists():
            print("[tune] 跳过不存在的目录：%s" % root, file=sys.stderr)
            continue
        if (root / "hybrid_report.json").is_file():
            found.append(root)
            continue
        for report in sorted(root.rglob("hybrid_report.json")):
            found.append(report.parent)
    # 去重（`--corpus a --corpus a/b` 这种重叠输入）
    seen: set[str] = set()
    unique: list[Path] = []
    for path in found:
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def page_sha(page: replay_mod.PageArtifacts) -> str:
    """页面的稳定标识：优先用原图 sha，缺图时退回 pack 里的 image 路径哈希。"""
    image = str((page.pack or {}).get("image") or "")
    if image and Path(image).is_file():
        try:
            return dataset_mod.image_sha256(image)
        except OSError:
            pass
    return dataset_mod.image_sha256(page.root / "hybrid_report.json")


def regression_fingerprint(
    samples_root: str = "samples", *, with_ood: bool = True
) -> tuple[set[str], set[str]]:
    """硬锚点的 sha 集合与名字集合。

    以 **sha 优先**：同一张图换个输出目录还是同一页，靠目录名认会把
    `_A_p4` 和 `p4` 判成两页；反过来盲测桶里的图如果正好是回归页，
    也应该整体让给回归（硬锚点必须每次全量跑）。
    """
    shas: set[str] = set()
    names: set[str] = set()
    resolved = dataset_mod.resolve_regression(samples_root)
    for group, tags in resolved.items():
        if group == "regression-ood" and not with_ood:
            continue
        for tag, path in tags.items():
            names.add(tag.lower())
            if path and Path(str(path)).is_file():
                try:
                    shas.add(dataset_mod.image_sha256(path))
                except OSError:
                    pass
    # 同一页在 `image_screenshots` / `base` 里可能是两份不同字节的副本
    # （`marketplace.png` 就发生过重下），所有副本的 sha 都要算进回归指纹。
    for tag in dataset_mod.REGRESSION_REDLINE:
        for candidate in Path(samples_root).glob(f"*/{tag}.*"):
            if candidate.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                try:
                    shas.add(dataset_mod.image_sha256(candidate))
                except OSError:
                    pass
    return shas, names


def split_pages(pages: list[Path], *, with_ood: bool = True) -> tuple[list, list, list]:
    """把页面目录切成 `dev / regression / blind` 三库（同一张图只算一次）。"""
    reg_shas, reg_names = regression_fingerprint(with_ood=with_ood)
    dev, reg, blind = [], [], []
    seen: set[str] = set()
    for directory in pages:
        page = replay_mod.load_page(directory)
        if page is None:
            continue
        sha = page_sha(page)
        if sha in seen:
            continue  # 同图多目录（`p4` 与 `_A_p4`）只入一次，避免重复计权
        seen.add(sha)
        name = directory.name.lower()
        if sha in reg_shas or any(tag in name for tag in reg_names):
            reg.append(page)
            continue
        if dataset_mod.split_for(sha) == "blind":
            blind.append(page)
        else:
            dev.append(page)
    return dev, reg, blind


def _report(name: str, pages, profile, feedback_path: str | None) -> dict:
    if not pages:
        return {"name": name, "count": 0, "score": None, "pages": []}
    result = search_mod.evaluate(pages, profile, feedback_path=feedback_path)
    print(
        "[tune] %-11s pages=%2d  score=%s"
        % (name, result["count"], round(result["score"], 4) if result["count"] else "-")
    )
    for row in result["pages"]:
        print(
            "[tune]   %-42s score=%7.4f  acc=%s/%s  deg=%s  changed=%s"
            % (
                Path(row["page"]).name,
                row["score"],
                row["accepted_rounds"],
                row["rounds"],
                row["degraded_rounds"],
                row["changed_decisions"],
            )
        )
    return {"name": name, **result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="零 Token 离线重放 + 有界寻优")
    parser.add_argument("--corpus", action="append", default=None, help="产物根目录（可多次）")
    parser.add_argument("--profile", default="", help="起始档案（默认 default）")
    parser.add_argument("--layers", default="gate,loop", help="可搜层（只接受 gate,loop）")
    parser.add_argument("--rounds", type=int, default=1, help="坐标下降圈数")
    parser.add_argument("--restarts", type=int, default=0, help="随机重启次数")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--feedback", default="", help="feedback.jsonl 路径（加权用）")
    parser.add_argument(
        "--no-ood-regression",
        action="store_true",
        help="把 p4/p5/p6 移出回归锚点（陌生页调参实验用；正式验收不要开）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只出三库报表，不搜索")
    parser.add_argument("--out", default="", help="候选档案输出路径（.json）")
    parser.add_argument("--report", default="", help="报表输出路径（.json）")
    args = parser.parse_args(argv)

    profile = TuningProfile.load(args.profile) if str(args.profile).strip() else TuningProfile.default()
    layers = [item.strip() for item in str(args.layers).split(",") if item.strip()]
    feedback_path = str(args.feedback).strip() or None

    pages = find_pages(args.corpus or [])
    if not pages:
        print("[tune] 没有找到任何 hybrid_report.json", file=sys.stderr)
        return 2
    dev, reg, blind = split_pages(pages, with_ood=not bool(args.no_ood_regression))
    print(
        "[tune] 三库：dev=%d regression=%d blind=%d（总计 %d）"
        % (len(dev), len(reg), len(blind), len(pages))
    )
    if not blind:
        print(
            "[tune] 注意：blind 为空 —— 现有缓存都是已知页，全被回归锚点接走了。"
            " 要拿到真正的盲测，请往 datasets/pool 加新图后跑 dataset_audit。"
        )
    if len(dev) < 2:
        print("[tune] Dev 少于 2 页，只能出报表、无法搜索", file=sys.stderr)

    baseline = {
        "dev": _report("Dev", dev, profile, feedback_path),
        "regression": _report("Regression", reg, profile, feedback_path),
        "blind": _report("Blind", blind, profile, None),
    }

    payload = {
        "profile_in": profile.name,
        "layers": layers,
        "counts": {"dev": len(dev), "regression": len(reg), "blind": len(blind)},
        "baseline": baseline,
    }

    if args.dry_run or len(dev) < 2:
        payload["search"] = None
        if args.dry_run:
            print("[tune] dry-run：不做搜索")
    else:
        outcome = search_mod.coordinate_descent(
            profile,
            dev,
            reg,
            layers=layers,
            rounds=max(1, int(args.rounds)),
            restarts=max(0, int(args.restarts)),
            seed=int(args.seed),
            feedback_path=feedback_path,
            progress=lambda line: print(line),
        )
        after = {
            "dev": _report("Dev*", dev, outcome.best_profile, feedback_path),
            "regression": _report("Reg*", reg, outcome.best_profile, feedback_path),
            "blind": _report("Blind*", blind, outcome.best_profile, None),
        }
        payload["search"] = outcome.as_dict()
        payload["after"] = after
        payload["candidate_profile"] = outcome.best_profile.to_dict()
        print(
            "[tune] dev %.4f → %.4f（%+.4f），评估 %d 次，regression 拦截 %d 次"
            % (
                outcome.baseline_score,
                outcome.best_score,
                outcome.best_score - outcome.baseline_score,
                outcome.evaluated,
                outcome.guard_rejections,
            )
        )
        if str(args.out).strip():
            target = outcome.best_profile.save(args.out)
            print("[tune] 候选档案 → %s（不会覆盖默认配置）" % target)

    if str(args.report).strip():
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("[tune] 报表 → %s" % target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
