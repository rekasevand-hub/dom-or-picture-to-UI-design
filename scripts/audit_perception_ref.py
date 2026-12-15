# -*- coding: utf-8 -*-
"""真实 REF 原图感知审计 CLI（零 Token、只读源码库）。

对传入的真实参考原图逐页执行 `build_grounding_pack`，输出结构化 JSON 与 Markdown：
逐页 `base_s / repair_s / total_s / repair_ocr_calls`、清洗前缀明细、驳回假位图明细、
补空格明细，以及内置硬反例误杀检查。

用法：
  python scripts/audit_perception_ref.py --out output/_v281_perf_and_gate/after \
      --item p4="C:/.../测试4.png" --item p5="C:/.../测试5.png"

脚本只做审计，不改任何业务状态；所有产物默认写到 `--out`（应在 output/ 下，不入库）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.app.services.structure import image_contract as ic  # noqa: E402
from src.hybrid import core, perception_repair as pr  # noqa: E402

#: 审计内置硬反例：这些真实业务串/专名在最终文本里必须原样保留（不能因剥字/插空格损坏）。
PROTECTED_TOKENS = (
    "DeepSeek",
    "JavaScript",
    "TypeScript",
    "GitHub",
    "iPhone",
    "MySQL",
    "Santa Tracker",
    "工艺建模",
    "共2条数据",
    "￥0.0232",
    "K线图",
    "5款可选",
    "谷时￥0.0116",
    "B171402-006",
)


def _parse_items(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise SystemExit(f"--item 需要 page=image 形式：{raw}")
        page, path = raw.split("=", 1)
        page = page.strip()
        if not page or not path.strip():
            raise SystemExit(f"--item 解析失败：{raw}")
        out[page] = path.strip()
    return out


def _snapshot(texts: list[dict]) -> list[dict]:
    return [
        {
            "text": str(t.get("text") or ""),
            "box": list(t.get("box") or []),
            "prefix_stripped": bool(t.get("prefix_stripped")),
            "leading_icon": bool(t.get("leading_icon")),
        }
        for t in texts
    ]


def audit_page(page: str, image_path: str, out_dir: Path) -> dict:
    """对单页跑一次真实感知 + 打点。"""
    state = {"calls": 0, "ocr_s": 0.0}
    orig_ocr = ic.extract_ocr_observations

    def counted_ocr(path):
        t0 = time.perf_counter()
        try:
            return orig_ocr(path)
        finally:
            state["calls"] += 1
            state["ocr_s"] += time.perf_counter() - t0

    ic.extract_ocr_observations = counted_ocr

    stages: dict[str, dict] = {}
    details = {
        "prefixes_cleaned": [],
        "icon_slots_fixed": [],
        "interior_icons_fixed": [],
        "fake_bitmap_cells": [],
        "word_gaps_fixed": [],
    }
    clean_state: dict[str, list] = {}

    orig_clean = core._clean_ocr_labels

    def counted_clean(texts, image):
        clean_state["before"] = _snapshot(texts)
        result = orig_clean(texts, image)
        clean_state["after"] = _snapshot(result[0])
        return result

    core._clean_ocr_labels = counted_clean

    def wrap(orig, bucket, kind):
        def wrapper(*args, **kwargs):
            texts = args[0] if args else kwargs.get("texts")
            before = _snapshot(texts) if isinstance(texts, list) else []
            c0, t0 = state["calls"], time.perf_counter()
            try:
                result = orig(*args, **kwargs)
            finally:
                dt = time.perf_counter() - t0
                s = stages.setdefault(bucket, {"seconds": 0.0, "ocr_calls": 0})
                s["seconds"] += dt
                s["ocr_calls"] += state["calls"] - c0
            after = _snapshot(texts) if isinstance(texts, list) else []
            if kind == "a1":
                for b, a in zip(before, after):
                    if b["text"].strip() != a["text"].strip() and (
                        b["text"].strip().startswith(a["text"].strip())
                        or a["text"].strip() in b["text"]
                    ):
                        details["icon_slots_fixed"].append(
                            {"before": b["text"], "after": a["text"], "box": a["box"]}
                        )
            elif kind == "interior":
                for b, a in zip(before, after):
                    if b["text"].strip() != a["text"].strip():
                        details["interior_icons_fixed"].append(
                            {"before": b["text"], "after": a["text"], "box": a["box"]}
                        )
            elif kind == "gaps":
                for b, a in zip(before, after):
                    if b["text"].strip() != a["text"].strip():
                        details["word_gaps_fixed"].append(
                            {"before": b["text"], "after": a["text"], "box": a["box"]}
                        )
            elif kind == "reclaim":
                if isinstance(result, dict) and result.get("cells"):
                    added = [
                        {"text": a["text"], "box": a["box"]}
                        for a, b in zip(after, before) if a["box"] not in [x["box"] for x in before]
                    ]
                    details["fake_bitmap_cells"].append(
                        {
                            "cells": int(result.get("cells") or 0),
                            "assets": int(result.get("assets") or 0),
                            "recovered": added,
                        }
                    )
            return result

        return wrapper

    orig_a1 = pr.repair_icon_slots
    orig_a2i = pr.strip_interior_icons
    orig_a2r = pr.reclaim_fake_bitmap_cells
    orig_a3 = pr.repair_word_gaps

    pr.repair_icon_slots = wrap(orig_a1, "A1", "a1")
    pr.strip_interior_icons = wrap(orig_a2i, "A2", "interior")
    pr.reclaim_fake_bitmap_cells = wrap(orig_a2r, "A2", "reclaim")
    pr.repair_word_gaps = wrap(orig_a3, "A3", "gaps")

    try:
        t0 = time.perf_counter()
        pack = core.build_grounding_pack(image_path, out_dir)
        wall = time.perf_counter() - t0
    finally:
        ic.extract_ocr_observations = orig_ocr
        core._clean_ocr_labels = orig_clean
        pr.repair_icon_slots = orig_a1
        pr.strip_interior_icons = orig_a2i
        pr.reclaim_fake_bitmap_cells = orig_a2r
        pr.repair_word_gaps = orig_a3

    meta = pack.get("meta") or {}
    repair_s = sum(s["seconds"] for s in stages.values())
    base_s = wall - repair_s
    repair_calls = sum(s["ocr_calls"] for s in stages.values())
    clean_before = clean_state.get("before") or []
    clean_after = clean_state.get("after") or []
    # 清洗前缀明细：只挑 _clean_ocr_labels 标记了 prefix_stripped 的项，按同行 + 尾串
    # 从清洗前快照里找回原始文案（清洗会同时做 _reading_order 与去重，不能按下标配）。
    used_before: set[int] = set()
    for a in clean_after:
        a_text = str(a.get("text") or "").strip()
        a_box = list(a.get("box") or [])
        if not a.get("prefix_stripped"):
            continue
        norm_a = a_text.replace(" ", "")
        best_index = None
        for index, b in enumerate(clean_before):
            if index in used_before:
                continue
            b_text = str(b.get("text") or "").strip()
            b_box = list(b.get("box") or [])
            if len(b_box) != 4 or len(a_box) != 4 or abs(b_box[1] - a_box[1]) > 3:
                continue
            if b_text.replace(" ", "").endswith(norm_a) and len(b_text) > len(a_text):
                best_index = index
                break
        if best_index is not None:
            used_before.add(best_index)
            details["prefixes_cleaned"].append(
                {
                    "before": clean_before[best_index]["text"],
                    "after": a_text,
                    "box": clean_before[best_index]["box"],
                }
            )
    final_texts = [
        {"text": str(t.get("text") or ""), "box": list(t.get("box") or [])}
        for t in json.loads((out_dir / "ocr_truth.json").read_text(encoding="utf-8"))
    ]

    # 硬反例检查：若清洗后文本（或原始 OCR 串）含受保护 token，最终文本必须完整保留。
    corpus_before = [x["text"] for x in (clean_before or clean_after)]
    corpus_final = [x["text"] for x in final_texts]
    protected_issues = []
    for token in PROTECTED_TOKENS:
        if any(token in text for text in corpus_before):
            if not any(token in text for text in corpus_final):
                protected_issues.append({"token": token, "why": "raw had token, final lost/altered it"})
    # 结构不变量：最终相对清洗后只允许 剥首字 / 摘 1 汉字 / 插入空格 / 新增恢复格
    structural_issues = []
    by_box_final = {tuple(x["box"]): x["text"] for x in final_texts}
    for item in clean_after:
        text = item["text"].strip()
        if not text:
            continue
        new = by_box_final.get(tuple(item["box"]))
        if new is None:
            continue
        if new == text:
            continue
        if new.replace(" ", "") == text.replace(" ", "") and len(new) >= len(text):
            continue  # 仅插空格
        if new == text[1:]:
            continue  # A1 剥首字
        if len(new.replace(" ", "")) == len(text.replace(" ", "")) - 1:
            continue  # A2 摘 1 个孤立图标字
        structural_issues.append({"before": text, "after": new, "box": item["box"]})

    raw_calls = meta.get("repair_ocr_calls")
    if isinstance(raw_calls, dict):
        meta_calls = int(raw_calls.get("total") or 0)
        call_stages = {k: int(v or 0) for k, v in raw_calls.items() if k != "total"}
    elif raw_calls is not None:
        meta_calls = int(raw_calls)
        call_stages = {}
    else:
        meta_calls = 0
        call_stages = {}
    return {
        "page": page,
        "image": image_path,
        "wall_s": round(wall, 2),
        "base_s": round(base_s, 2),
        "repair_s": round(repair_s, 2),
        "total_s": round(wall, 2),
        "perception_seconds": meta.get("perception_seconds"),
        "perception_base_seconds": meta.get("perception_base_seconds"),
        "perception_repair_seconds": meta.get("perception_repair_seconds"),
        "repair_ocr_calls": int(meta_calls or repair_calls),
        "repair_ocr_calls_meta_stages": call_stages,
        "repair_ocr_calls_measured": repair_calls,
        "repair_ocr_seconds_measured": round(state["ocr_s"], 2),
        "stages": {k: {"seconds": round(v["seconds"], 2), "ocr_calls": v["ocr_calls"]} for k, v in sorted(stages.items())},
        "texts": meta.get("text_count"),
        "fixed": {
            k: meta.get(k)
            for k in (
                "pseudo_icons_stripped",
                "latin_space_fixed",
                "icon_slot_fixed",
                "interior_icons_fixed",
                "cells_recovered",
                "cell_duplicate_assets",
                "word_gaps_fixed",
            )
        },
        "details": details,
        "final_texts": final_texts,
        "checks": {
            "protected_tokens_ok": not protected_issues,
            "protected_issues": protected_issues,
            "structural_ok": not structural_issues,
            "structural_issues": structural_issues,
        },
    }


def _markdown(rows: list[dict]) -> str:
    lines = [
        "# 真实 REF 原图感知审计（零 Token）",
        "",
        "| 页 | base_s | repair_s | total_s | repair_ocr_calls | texts | 修复明细 | 硬反例 |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for row in rows:
        fixed = row.get("fixed") or {}
        fixed_txt = " ".join(f"{k}={v}" for k, v in fixed.items() if v) or "0"
        checks = "OK" if row["checks"]["protected_tokens_ok"] and row["checks"]["structural_ok"] else "FAIL"
        lines.append(
            f"| {row['page']} | {row['base_s']} | {row['repair_s']} | {row['total_s']} | "
            f"{row['repair_ocr_calls']} | {row.get('texts')} | {fixed_txt} | {checks} |"
        )
    lines.append("")
    lines.append("## 逐页明细")
    for row in rows:
        lines.append(f"### {row['page']}（{row['image']}）")
        det = row["details"]
        lines.append(f"- 清洗前缀：{len(det['prefixes_cleaned'])} 条；图标槽位剥离：{len(det['icon_slots_fixed'])} 条；格内图标摘字：{len(det['interior_icons_fixed'])} 条")
        lines.append(f"- 驳回假位图：{len(det['fake_bitmap_cells'])} 组；补空格：{len(det['word_gaps_fixed'])} 条")
        for item in det["prefixes_cleaned"]:
            lines.append(f"  - 前缀 `{item['before']}` → `{item['after']}`")
        for item in det["icon_slots_fixed"]:
            lines.append(f"  - 槽位 `{item['before']}` → `{item['after']}`")
        for item in det["interior_icons_fixed"]:
            lines.append(f"  - 格内 `{item['before']}` → `{item['after']}`")
        for item in det["fake_bitmap_cells"]:
            rec = "；".join(f"`{x['text']}`" for x in item.get("recovered") or [])
            lines.append(f"  - 驳回假位图 {item['cells']} 格 / {item['assets']} 片 → 恢复 {rec or '—'}")
        for item in det["word_gaps_fixed"]:
            lines.append(f"  - 空格 `{item['before']}` → `{item['after']}`")
        if not row["checks"]["protected_tokens_ok"] or not row["checks"]["structural_ok"]:
            lines.append(f"- **检查失败**：{row['checks']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 REF 原图感知审计（零 Token）")
    parser.add_argument("--out", required=True, help="输出目录（建议 output/ 下）")
    parser.add_argument(
        "--item",
        action="append",
        default=[],
        help="page=image 路径，可重复传入（按传入顺序审计）",
    )
    args = parser.parse_args(argv)
    items = _parse_items(args.item)
    if not items:
        parser.error("至少传入一个 --item page=image")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for page, image in items.items():
        page_dir = out / page
        page_dir.mkdir(parents=True, exist_ok=True)
        print(f"[audit] {page} <- {image}", flush=True)
        row = audit_page(page, image, page_dir)
        rows.append(row)
        print(
            f"[audit] {page} base={row['base_s']}s repair={row['repair_s']}s "
            f"total={row['total_s']}s calls={row['repair_ocr_calls']} "
            f"texts={row['texts']} checks={row['checks']['protected_tokens_ok'] and row['checks']['structural_ok']}",
            flush=True,
        )
    (out / "audit.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (out / "AUDIT.md").write_text(_markdown(rows), encoding="utf-8")
    bad = [r["page"] for r in rows if not (r["checks"]["protected_tokens_ok"] and r["checks"]["structural_ok"])]
    print("[audit] wrote", out / "audit.json", "bad=", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
