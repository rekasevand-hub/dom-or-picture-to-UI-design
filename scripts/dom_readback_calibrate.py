# -*- coding: utf-8 -*-
"""DOM → Figma 回读校准（离线，零 Token）：把回读树和 DOM 真值对一遍账。

用法：
    # 只看计划，不改设计稿
    python scripts/dom_readback_calibrate.py --run output/run_market

    # 写回设计稿（另存一份 12_design_calibrated.json，同时落校准报告）
    python scripts/dom_readback_calibrate.py --run output/run_market --apply

输入（都在 run 目录里）：
    00_dom.json           浏览器 getBoundingClientRect 真值
    12_design.json        发射用的 DesignSpec
    figma/readback.json   Figma 回读树（没有就什么也做不了，如实报错）

输出：
    readback_calibration.json   计划 + 逐节点 delta + 跳过原因
    12_design_calibrated.json   校准后的设计稿（仅 --apply）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.app.services.rendering.dom_readback_calibration import (  # noqa: E402
    calibrate_design,
    plan_calibration,
)


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DOM vs Figma 回读的确定性几何校准")
    parser.add_argument("--run", required=True, type=Path, help="单页产物目录")
    parser.add_argument("--readback", type=Path, default=None,
                        help="回读树（默认 <run>/figma/readback.json）")
    parser.add_argument("--design", type=Path, default=None,
                        help="设计稿（默认 <run>/12_design.json）")
    parser.add_argument("--dom", type=Path, default=None,
                        help="DOM 真值（默认 <run>/00_dom.json）")
    parser.add_argument("--origin", default="22000,0", help="画板原点 x,y")
    parser.add_argument("--tolerance", type=float, default=1.0, help="判定漂移的容差 px")
    parser.add_argument("--max-shift", type=float, default=24.0,
                        help="超过这个位移只记账不动手（多半是配错节点）")
    parser.add_argument("--apply", action="store_true", help="把计划写回设计稿")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    run: Path = args.run
    readback_path = args.readback or (run / "figma" / "readback.json")
    design_path = args.design or (run / "12_design.json")
    dom_path = args.dom or (run / "00_dom.json")
    for path in (readback_path, design_path, dom_path):
        if not path.is_file():
            print(f"[missing] {path}", file=sys.stderr)
            return 2
    origin = tuple(float(v) for v in str(args.origin).split(","))
    design = _load(design_path)
    dom_nodes = _load(dom_path)
    readback = _load(readback_path)

    plan = (
        calibrate_design(
            design,
            dom_nodes,
            readback,
            origin=(origin[0], origin[1]),
            tolerance=args.tolerance,
            max_shift=args.max_shift,
        )
        if args.apply
        else plan_calibration(
            design,
            dom_nodes,
            readback,
            origin=(origin[0], origin[1]),
            tolerance=args.tolerance,
            max_shift=args.max_shift,
        )
    )
    report_path = run / "readback_calibration.json"
    report_path.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    counts = plan.get("counts") or {}
    print(
        "[plan] compared %s / changes %s / skipped %s -> %s"
        % (
            counts.get("compared"),
            counts.get("changes"),
            counts.get("skipped"),
            report_path,
        )
    )
    for entry in plan.get("entries") or []:
        print(
            "  %-28s %-34s dx=%+.1f dy=%+.1f dw=%+.1f dh=%+.1f"
            % (
                entry.get("node"),
                ",".join(entry.get("reasons") or []),
                (entry.get("delta") or {}).get("dx", 0),
                (entry.get("delta") or {}).get("dy", 0),
                (entry.get("delta") or {}).get("dw", 0),
                (entry.get("delta") or {}).get("dh", 0),
            )
        )
    if args.apply:
        out = run / "12_design_calibrated.json"
        out.write_text(
            json.dumps(design, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        print(f"[apply] {plan.get('applied')} 个节点已校准 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
