# -*- coding: utf-8 -*-
"""逃生舱位图回填：把采集期截下的 2× 透明 PNG 塞进设计稿。

为什么要有这一层
----------------
`capture.capture_escape_rasters()` 只负责"把超纲视觉截下来"，它不知道 DesignSpec
长什么样；`providers/dom.py` 只负责"承认这里有个 image 图元"，它拿不到像素。
两边靠 `escapePng`（相对 run 根的路径）对接，真正把字节读进来的是这里。

为什么走 imageBase64 而不是新加一种资源类型
--------------------------------------------
Figma 与 Axure 两个出口都已经能画 image（`create_image` / RP8 的图片部件），
走既有字段意味着两端零改动就能吃到这张图；新增资源类型反而要在两个适配器、
IR 投影、降级账本上各开一条支路。
"""

from __future__ import annotations

import base64
from pathlib import Path

# 逃生舱位图的天然尺寸是元素盒的 scale 倍；Figma/SVG 都按盒子缩放，这里不需要
# 再做任何裁剪计算，只要把字节挂上去。
DEFAULT_SCALE = 2


def backfill_escape_rasters(design: dict, run_dir: str | Path) -> int:
    """把 `escapePng` 指向的 PNG 读成 imageBase64，返回回填成功的块数。

    找不到文件时**不抛错**：逃生舱是视觉增强，缺一张图不应该让整页发射失败；
    该图元的 `rasterizedFrom` 仍会留在设计稿里，`13_degradations.json` 能看出
    它本该是位图（`evidence` 里带 reason）。
    """
    run_root = Path(run_dir)
    filled = 0
    for element in design.get("elements") or []:
        if not isinstance(element, dict):
            continue
        relative = str(element.get("escapePng") or "").strip()
        if not relative:
            continue
        path = run_root / relative
        if not path.is_file():
            continue
        try:
            payload = path.read_bytes()
        except OSError:
            continue
        if not payload:
            continue
        element["imageBase64"] = base64.b64encode(payload).decode("ascii")
        element["type"] = "image"
        style = element.get("style")
        if not isinstance(style, dict):
            style = {}
            element["style"] = style
        # 位图自己带像素，底色留透明：垫一层实色会在圆角外/旋转后露出方块边。
        style["fillColor"] = "transparent"
        style.pop("gradient", None)
        element["rasterizedFrom"] = str(
            element.get("escapeReason") or "css-effect"
        )
        element["rasterizedScale"] = int(
            element.get("escapeScale") or DEFAULT_SCALE
        )
        # 位图已经包含整棵子树的像素，裁切信息对它是多余的（Scaling 已对齐盒子）。
        element.pop("clip", None)
        element.pop("clipToBounds", None)
        filled += 1
    return filled
