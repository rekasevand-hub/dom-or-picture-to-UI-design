# -*- coding: utf-8 -*-
"""高精混合路线最小原型：`图 → 真值资产包 → qwen3-vl-plus HTML → 现有 --route dom → Figma/Axure`。

为什么单独一支脚本
------------------
本轮只验证"三段式能不能串起来、每一段各值多少分"，不改任何已封版路径。所以：
`omni-cv` / `dom` 的编译器、感知、发射一行都不动，全部通过**现有入口**调用
（`build_physical_plan` / `src.main` / `figma_replay.py`）。

三段各自的职责与边界：
1. **真值资产包**（确定性，无模型）：OCR 文本 + 顶层区块骨架 + 真实位图素材。
   模型拿到的只有"图 + 这些事实"，坐标不靠它猜。
2. **HTML 合成**（qwen3-vl-plus，最多 2 轮，0 Bridge 往返）：Round 1 出稿、
   浏览器内渲染打分；Round 2 拿"原图 vs Round 1"并排图精修；**Round 2 变差就回退**。
3. **双端发射**：胜出 HTML 直接喂 `--route dom`，Figma 走 `:8765` 真机导出、
   Axure 走 `.rp` 两次渲染逐字节校验。

用法：
    python scripts/hybrid_html_prototype.py --image samples/base/marketplace.png \
        --out output/hybrid_marketplace --rounds 2
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SCHEMA_VERSION = "hybrid-grounding-pack/1.0"
# 提示词里给模型看的图最大边长：太大只会烧 token，坐标一律按真实 W×H 传。
PROMPT_IMAGE_MAX_EDGE = 1400
# 素材候选：面积与"非平坦度"双门槛，用来挑 Logo / 头像 / 插画这类真实位图。
ASSET_MIN_AREA = 900
ASSET_MAX_AREA_RATIO = 0.08
ASSET_VARIANCE_MIN = 26.0
# Round 1 的重试次数：同一 prompt 上模型偶尔会把深色页写成浅色，重试一次取较好的那份。
ROUND1_ATTEMPTS = 2
# Round 1 的重试次数：同一 prompt 上模型偶尔会把深色页写成浅色，重试一次取较好的那份。
ROUND1_ATTEMPTS = 2


# ── 阶段一：真值资产包 ──────────────────────────────────────────────────────


def _hex_colour(pixel: Any) -> str:
    return "#{:02x}{:02x}{:02x}".format(int(pixel[0]), int(pixel[1]), int(pixel[2]))


def _dominant_colour(image, box: list[int]) -> str:
    """区块主色：取盒内下采样后的中位色，比平均值更抗文字/边框干扰。"""
    import numpy as np

    x, y, w, h = (int(v) for v in box)
    h_img, w_img = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w_img, x + w), min(h_img, y + h)
    if x1 <= x0 or y1 <= y0:
        return "#ffffff"
    patch = image[y0:y1:4, x0:x1:4]
    if patch.size == 0:
        return "#ffffff"
    flat = patch.reshape(-1, patch.shape[-1])
    median = np.median(flat, axis=0)
    return _hex_colour(median)


def _extract_asset_crops(image, text_boxes: list[list[int]], out_dir: Path) -> list[dict]:
    """从原图里挑"真实位图素材"并裁出来（Logo / 头像 / 插画）。

    判据刻意保守：先抹掉 OCR 文本框（文字由 HTML 原生写，裁进来只会变成糊字），
    再找"颜色不平坦 + 面积够 + 不是整块底色"的连通域。宁少不滥——多裁一块背景
    就会让模型拿它当插图用，反而更差。
    """
    import cv2
    import numpy as np

    h, w = image.shape[:2]
    rgb = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.shape[2] == 3 else image
    # 局部方差图：平坦底色方差近 0，Logo/插画/照片明显更高。
    blur = cv2.GaussianBlur(rgb, (7, 7), 0)
    lap = cv2.Laplacian(blur, cv2.CV_32F, ksize=3)
    energy = cv2.blur(np.abs(lap), (15, 15))
    mask = (energy > 6.0).astype(np.uint8) * 255
    for box in text_boxes:
        try:
            x, y, bw, bh = (int(v) for v in box)
        except (TypeError, ValueError):
            continue
        cv2.rectangle(mask, (x - 2, y - 2), (x + bw + 2, y + bh + 2), 0, -1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    candidates = []
    for index in range(1, count):
        x, y, bw, bh, area = stats[index]
        if bw < 12 or bh < 12:
            continue
        if area < ASSET_MIN_AREA or area > w * h * ASSET_MAX_AREA_RATIO:
            continue
        # 整页级别的"连通域"不是素材，是背景：白底页上文字+控件会连成一整片，
        # 一旦把它裁成 assets/crop_0.png，模型就会 <img> 铺满全页拿到 99.86 分的
        # 假成绩（FluxWeaver 实测过），而且下游一个字都不可编辑。
        if bw > w * 0.6 and bh > h * 0.6:
            continue
        patch = image[y : y + bh, x : x + bw]
        if patch.size == 0:
            continue
        if float(np.std(patch.reshape(-1, 3))) < ASSET_VARIANCE_MIN:
            continue
        candidates.append((int(area), [int(x), int(y), int(bw), int(bh)]))
    # 大块优先；重叠超过一半的丢掉（同一张插图被切碎的概率很高）。
    candidates.sort(reverse=True)
    kept: list[list[int]] = []
    for area, box in candidates:
        if any(_overlap_ratio(box, other) > 0.5 for other in kept):
            continue
        kept.append(box)
        if len(kept) >= 8:
            break
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for order, box in enumerate(sorted(kept, key=lambda b: (b[1], b[0]))):
        x, y, bw, bh = box
        crop = image[y : y + bh, x : x + bw]
        name = f"crop_{order}.png"
        _write_png(assets_dir / name, crop)
        records.append(
            {
                "path": f"assets/{name}",
                "box": [x, y, bw, bh],
                "kind": "illustration" if bw * bh > 4096 else "icon",
            }
        )
    return records


def _overlap_ratio(a: list[int], b: list[int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    return inter / float(min(aw * ah, bw * bh) or 1)


def _write_png(path: Path, array) -> None:
    from PIL import Image

    Image.fromarray(array).save(path)


def _read_rgb(path: str | Path):
    from PIL import Image

    return __import__("numpy").array(Image.open(path).convert("RGB"))


def build_grounding_pack(image_path: str | Path, out_dir: Path) -> dict[str, Any]:
    """阶段一：确定性真值资产包（不调模型，~5s）。"""
    from src.app.services.structure.physical_perception import build_physical_plan

    image_path = Path(image_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    plan, report = build_physical_plan(str(image_path), omniparser_url="")
    seconds_perception = time.time() - started
    image = _read_rgb(image_path)
    height, width = image.shape[:2]

    nodes = plan.get("nodes") or []
    text_nodes = [n for n in nodes if n.get("type") == "text"]
    ocr_texts = [
        {
            "box": [int(v) for v in (n.get("bbox") or [0, 0, 0, 0])],
            "text": str(n.get("text") or "").strip(),
        }
        for n in text_nodes
        if str(n.get("text") or "").strip()
    ]
    text_boxes = [item["box"] for item in ocr_texts]

    # 区域骨架：只取顶层容器（parent_id 为空）+ 面积前 10，宏观布局锚点。
    top = [
        n
        for n in nodes
        if n.get("type") == "container" and n.get("parent_id") is None
    ]
    top.sort(key=lambda n: -(n["bbox"][2] * n["bbox"][3]))
    regions = [
        {
            "box": [int(v) for v in n["bbox"]],
            "role": str(n.get("role") or "block"),
            "bg": _dominant_colour(image, n["bbox"]),
        }
        for n in top[:10]
    ]
    assets = _extract_asset_crops(image, text_boxes, out_dir)

    pack = {
        "schema_version": SCHEMA_VERSION,
        "image": str(image_path),
        "canvas": {
            "width": int(width),
            "height": int(height),
            # 整页底色：模型最常犯的错就是把深色页写成白底，直接把它钉进 HTML。
            "background": _dominant_colour(image, [0, 0, width, height]),
        },
        "regions": regions,
        "ocr_texts": ocr_texts,
        "assets": assets,
        "meta": {
            "perception_seconds": round(seconds_perception, 2),
            "containers": report.containers,
            "rows": report.rows,
            "icons": report.icons,
            "omniparser": report.omniparser,
            "ocr_count": len(ocr_texts),
            "region_count": len(regions),
            "asset_count": len(assets),
        },
    }
    (out_dir / "grounding_pack.json").write_text(
        json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return pack


# ── 阶段二：HTML 合成 + 浏览器内精修 ────────────────────────────────────────


def _data_uri(path: Path, max_edge: int | None = None) -> str:
    from PIL import Image

    image = Image.open(path).convert("RGB")
    if max_edge and max(image.size) > max_edge:
        ratio = max_edge / float(max(image.size))
        image = image.resize(
            (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
            Image.LANCZOS,
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _pack_digest(pack: dict) -> str:
    payload = json.dumps(
        {
            "canvas": pack["canvas"],
            "regions": pack["regions"],
            "ocr_texts": pack["ocr_texts"],
            "assets": pack["assets"],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


SYSTEM_PROMPT = (
    "你是资深前端工程师，负责把一张 UI 截图复刻成**单文件 HTML+CSS**。"
    "只输出 HTML 代码，不要解释，不要 Markdown 围栏。"
)

ROUND1_RULES = """硬性约束（违反任意一条都算失败）：
1. 输出一个完整 HTML 文档：`<!DOCTYPE html>` + `<html>` + `<head><style>` + `<body>`，CSS 必须内联在
   `<style>` 里，**禁止**任何外网资源（CDN/字体链接/图标库）。
2. 页面画布**严格等于** {W}px × {H}px，底色用 `canvas.background`（深色页不要写成白底）：`html,body{{margin:0;padding:0;width:{W}px;height:{H}px;overflow:hidden}}`。
3. 主结构**必须用绝对定位**，不要用 flex/grid 排整页：
   - 每个 `regions[i]` 落成一个 `<div class="region" style="position:absolute;left:{{x}}px;top:{{y}}px;
     width:{{w}}px;height:{{h}}px">`（背景色用它的 `bg`）；
   - 每条 `ocr_texts[i]` 按它自己的 `box` 绝对定位：`position:absolute;left/top` 用 box 的 x/y，
     `width` 用 box 的 w（`white-space:nowrap` 防折行），`font-size` 取 box 高度的 0.62~0.72 倍；
   - 需要居中/两端对齐的，只在**该元素内部**用 flex（`display:flex;align-items:center`），
     绝不要用它来排页面骨架。
4. 字体栈统一用：`'Noto Sans SC', 'Open Sans', 'Microsoft YaHei', sans-serif`。
5. 交互控件必须用标准语义标签：`<input>` / `<textarea>` / `<button>` / `<table><thead><tbody><tr><th><td>`，
   同样按 box 绝对定位、给出真实宽高；不要用 div 假装输入框或按钮。
6. `assets` 里的真实素材必须用 `<img src="assets/xxx.png">`（路径原样），按它的 box 绝对定位，
   **禁止**用假 SVG / 渐变块替代。
7. 所有文案逐字来自 `ocr_texts`，不得改写；表格必须**一行不漏**、列顺序与图一致。
   `ocr_texts` 有多少条，页面上就该出现多少个文本节点——**同一段文案不许出现两次**，
   表格/表单也**只能出现一次**（不要复制一整块当"背景"或"占位"）。
8. 配色用 hex（原图深色就是深色）；渐变用 `linear-gradient`；圆角/描边/阴影按图还原。

参考写法（只示意定位方式，具体数值按给你的 box 填）：
```html
<div class="region" style="position:absolute;left:0;top:0;width:220px;height:{H}px;background:#1f2733"></div>
<div style="position:absolute;left:24px;top:86px;width:120px;height:22px;font-size:14px;color:#e6edf3">首页</div>
```
`regions` 是宏观骨架，`ocr_texts` 是逐条文字与精确 box —— 按它们摆，不要凭感觉重排。
"""


def _user_round1(pack: dict, image_uri: str) -> list[dict]:
    canvas = pack["canvas"]
    facts = json.dumps(
        {
            "canvas": canvas,
            "regions": pack["regions"],
            "ocr_texts": pack["ocr_texts"],
            "assets": pack["assets"],
        },
        ensure_ascii=False,
    )
    rules = ROUND1_RULES.format(W=canvas["width"], H=canvas["height"])
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": rules + "\n\n```json\n" + facts + "\n```"},
                {"type": "image_url", "image_url": {"url": image_uri}},
            ],
        },
    ]


def _user_round2(pack: dict, images: list[str], metrics: dict, notes: list[str]) -> list[dict]:
    canvas = pack["canvas"]
    prompt = (
        "给你两张图：第一张是**原图**，第二张是你上一轮生成的页面在浏览器里的渲染结果。\n"
        f"上一轮整图均差 {metrics.get('mean'):.3f}/255，within30 {metrics.get('within30'):.2f}%，"
        f"within15 {metrics.get('within15'):.2f}%。\n"
        "请只修正**看得见的偏差**：布局错位、字号/字重、配色、边框/圆角、间距、缺失元素、换行位置。\n"
        "已知线索：" + ("；".join(notes) if notes else "（无）") + "\n\n"
        + ROUND1_RULES.format(W=canvas["width"], H=canvas["height"])
        + "\n输出仍然是**完整**的单文件 HTML（不要只给 diff）。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                *[
                    {"type": "image_url", "image_url": {"url": uri}}
                    for uri in images
                ],
            ],
        },
    ]


def extract_html(raw: str) -> str:
    """从模型输出里取出 HTML 文档；顺便把常见的外网引用剔掉（离线可渲染）。"""
    text = str(raw or "")
    fence = re.search(r"```(?:html)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1)
    start = text.lower().find("<!doctype")
    if start < 0:
        start = text.lower().find("<html")
    if start > 0:
        text = text[start:]
    end = text.lower().rfind("</html>")
    if end >= 0:
        text = text[: end + len("</html>")]
    text = re.sub(r"<link[^>]+href=[\"']https?://[^\"']*[\"'][^>]*>", "", text, flags=re.I)
    text = re.sub(
        r"<script[^>]+src=[\"']https?://[^\"']*[\"'][^>]*>\s*</script>", "", text, flags=re.I
    )
    return text.strip()


def normalise_html(html: str, width: int, height: int, background: str = "") -> str:
    """把画布尺寸钉死：模型经常写出比原图更宽/更高的页面。

    `full_page` 截出来的图会被 score_pair 硬缩放到原图尺寸——宽 2934 缩到 1920
    等于整页横向压扁，均差直接飙到 25/255（FluxWeaver 实测 87.27 分，大半是这个）。
    所以两件事都做：① 在 `</head>` 前注入 html/body 的尺寸与 overflow（同一选择器
    下后面写的规则优先，能压住模型自己写的 body 宽度）；② 截图改成按视口裁剪。
    """
    bg = f"background:{background};" if background else ""
    style = (
        "<style id=\"hybrid-canvas\">html,body{margin:0;padding:0;"
        f"width:{int(width)}px;height:{int(height)}px;overflow:hidden;{bg}}}</style>"
    )
    if "</head>" in html.lower():
        index = html.lower().rfind("</head>")
        return html[:index] + style + html[index:]
    if "<body" in html.lower():
        index = html.lower().find("<body")
        return html[:index] + style + html[index:]
    return style + html


_UNITLESS_RE = re.compile(
    r"(?P<prop>left|top|right|bottom|width|height|margin|margin-left|margin-top|"
    r"margin-right|margin-bottom|padding|padding-left|padding-top|padding-right|"
    r"padding-bottom|border-radius|font-size|line-height|gap|letter-spacing)"
    r"\s*:\s*(?P<value>-?\d+(?:\.\d+)?)(?=$|[;\"'])",
    re.IGNORECASE,
)


def repair_css_units(html: str) -> tuple[str, int]:
    """给无单位的长度补 `px`。

    模型经常写 `style="left:424;top:133;width:240px"`——`left:424` 在 CSS 里**整条无效**，
    浏览器直接当没写，元素全部塌到 (0,0)。FluxWeaver 那版就是这样：DOM 采出来 152 个
    元素的 bbox 全是 `[0,0,…]`，下游判定互相遮挡后只剩 3 个容器，Axure 只出 4 个控件。
    这类错误纯属手滑，修起来是确定性的：只给"数字后面直接跟引号/分号"的补 px。
    """
    fixes = 0

    def replace(match: re.Match) -> str:
        nonlocal fixes
        fixes += 1
        return f"{match.group('prop')}:{match.group('value')}px"

    return _UNITLESS_RE.sub(replace, html), fixes


def render_html(html_path: Path, png_path: Path, width: int, height: int) -> dict:
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        context = browser.new_context(
            viewport={"width": int(width), "height": int(height)}, device_scale_factor=1
        )
        page = context.new_page()
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.goto(html_path.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(400)
        # 只截视口：页面溢出多少都按画布裁，和"用户看到的第一屏"一致。
        page.screenshot(
            path=str(png_path),
            clip={"x": 0, "y": 0, "width": int(width), "height": int(height)},
        )
        browser.close()
    return {"console_errors": errors[:5]}


def score_pair(ref_path: Path, render_path: Path) -> dict:
    from src.app.utils.pixel_metrics import compare_images
    import cv2
    import numpy as np

    ref = cv2.imread(str(ref_path))
    new = cv2.imread(str(render_path))
    if ref is None or new is None:
        return {"error": "unreadable"}
    if new.shape[:2] != ref.shape[:2]:
        new = cv2.resize(new, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    report = compare_images(ref, new)
    diff = report["diff"]
    peak = diff.max(axis=2)
    return {
        "mean": round(report["mean"], 3),
        "ink_mean": round(report["ink_mean"], 3),
        "within30": round(100.0 - float((peak > 30).mean() * 100.0), 2),
        "within15": round(100.0 - float((peak > 15).mean() * 100.0), 2),
        "over30_pct": round(report["over30_pct"], 2),
    }


def _side_by_side(ref_path: Path, other_path: Path, out_path: Path) -> Path:
    import cv2
    import numpy as np

    left = cv2.imread(str(ref_path))
    right = cv2.imread(str(other_path))
    if right.shape[:2] != left.shape[:2]:
        right = cv2.resize(right, (left.shape[1], left.shape[0]))
    canvas = np.concatenate([left, np.full((left.shape[0], 8, 3), 255, np.uint8), right], axis=1)
    cv2.imwrite(str(out_path), canvas)
    return out_path


def _misalignment_hints(ref_path: Path, render_path: Path, limit: int = 4) -> list[str]:
    """给 Round 2 的结构化线索：把差异最大的 40×40 块换算成百分比坐标。"""
    import cv2
    import numpy as np

    ref = cv2.imread(str(ref_path))
    new = cv2.imread(str(render_path))
    if new.shape[:2] != ref.shape[:2]:
        new = cv2.resize(new, (ref.shape[1], ref.shape[0]))
    diff = np.abs(new.astype(np.int16) - ref.astype(np.int16)).max(axis=2)
    height, width = diff.shape
    block = 40
    cells = []
    for y in range(0, height, block):
        for x in range(0, width, block):
            share = float((diff[y : y + block, x : x + block] > 40).mean())
            if share > 0.55:
                cells.append((share, x, y))
    cells.sort(reverse=True)
    hints = []
    for share, x, y in cells[:limit]:
        hints.append(
            "区域 x≈%d%% y≈%d%%（%d,%d）差异占比 %.0f%%"
            % (round(x * 100 / max(1, width)), round(y * 100 / max(1, height)), x, y, share * 100)
        )
    return hints


def text_coverage(html: str, pack: dict) -> float:
    """HTML 里逐字出现了多少条 OCR 文案（防"整页贴图"式作弊）。

    这张图是拿来验"文案 100% 忠实"的，所以覆盖率必须参与采纳判定：模型可以把
    原图裁片铺满全页刷到 99.86 分，但那样一个字符都没还原。
    """
    texts = [item.get("text", "") for item in pack.get("ocr_texts") or []]
    texts = [t for t in texts if len(t.strip()) >= 2]
    if not texts:
        return 1.0
    haystack = html.replace("\n", "")
    hit = sum(1 for t in texts if t.strip() in haystack)
    return round(hit / float(len(texts)), 3)


def _generate_and_score(messages, out_dir: Path, index: int, width: int, height: int, cfg, *, label: str, background: str = "") -> dict:
    """一次 VLM 生成 + 渲染 + 打分（Round 1/2 共用）。"""
    from src.app.services.llm.llm_service import call_vlm

    started = time.time()
    raw = call_vlm(messages, cfg)
    vlm_seconds = time.time() - started
    html, unit_fixes = repair_css_units(extract_html(raw))
    html = normalise_html(html, width, height, background)
    html_path = out_dir / f"{label}.html"
    html_path.write_text(html, encoding="utf-8")
    render_png = out_dir / f"{label}_browser.png"
    info = render_html(html_path, render_png, width, height)
    metrics = score_pair(ref_path_for(out_dir), render_png)
    coverage = text_coverage(html, json.loads((out_dir / "grounding_pack.json").read_text(encoding="utf-8")))
    return {
        "round": index,
        "html": str(html_path),
        "browser_png": str(render_png),
        "vlm_seconds": round(vlm_seconds, 2),
        "total_seconds": round(time.time() - started, 2),
        "html_chars": len(html),
        "console_errors": info["console_errors"],
        "metrics": metrics,
        "text_coverage": coverage,
        "css_unit_fixes": unit_fixes,
        "accepted": False,
    }


def ref_path_for(out_dir: Path) -> Path:
    """从 run 目录里的 pack 反查原图路径（_generate_and_score 只需要打分用）。"""
    pack_path = out_dir / "grounding_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    return Path(pack["image"])


def compose_html(pack: dict, ref_path: Path, out_dir: Path, *, rounds: int, cfg) -> dict:
    """跑 1~2 轮合成；返回胜出稿与逐轮成绩。"""
    from src.app.services.llm.llm_service import call_vlm

    canvas = pack["canvas"]
    width, height = int(canvas["width"]), int(canvas["height"])
    image_uri = _data_uri(ref_path, PROMPT_IMAGE_MAX_EDGE)
    rounds_report: list[dict] = []
    best: dict | None = None
    previous_png: Path | None = None

    attempts = max(1, int(ROUND1_ATTEMPTS))
    for index in range(1, max(1, rounds) + 1):
        if index == 1:
            # Round 1 允许重试：同一个 prompt 上模型偶尔会把深色页面写成浅色（实测
            # marketplace 一轮 95.69、下一轮 57.82，整页亮底）。重试一次取较好的那份，
            # 比事后猜"为什么这次崩了"便宜得多。
            candidates = []
            for attempt in range(1, attempts + 1):
                messages = _user_round1(pack, image_uri)
                entry = _generate_and_score(
                    messages, out_dir, index if attempts == 1 else attempt,
                    width, height, cfg, label=f"r1a{attempt}",
                    background=str(canvas.get("background") or ""),
                )
                candidates.append(entry)
                print(
                    "[vlm ] round 1.%d  chars=%d  vlm=%.1fs  w30=%.2f w15=%.2f mean=%.3f"
                    % (
                        attempt,
                        entry["html_chars"],
                        entry["vlm_seconds"],
                        entry["metrics"].get("within30", 0),
                        entry["metrics"].get("within15", 0),
                        entry["metrics"].get("mean", 0),
                    )
                )
            for item in candidates:
                # 覆盖率 <60% 视为"没在还原页面"（整页贴图 / 大面积留白），不参与择优。
                item["usable"] = item.get("text_coverage", 0) >= 0.6
            usable_pool = [item for item in candidates if item["usable"]] or candidates
            best_candidate = max(
                usable_pool, key=lambda item: item["metrics"].get("within30", 0)
            )
            for entry in candidates:
                entry["accepted"] = entry is best_candidate
                entry["round"] = 1
                rounds_report.append(entry)
            best_candidate["accepted"] = True
            if best is None or best_candidate["metrics"]["within30"] > best["metrics"]["within30"]:
                best = best_candidate
            previous_png = Path(best_candidate["browser_png"])
            continue
        else:
            pair_path = out_dir / f"round{index - 1}_pair.png"
            _side_by_side(ref_path, previous_png, pair_path)  # 留档给人看
            messages = _user_round2(
                pack,
                [
                    _data_uri(ref_path, PROMPT_IMAGE_MAX_EDGE),
                    _data_uri(previous_png, PROMPT_IMAGE_MAX_EDGE),
                ],
                rounds_report[-1]["metrics"],
                _misalignment_hints(ref_path, previous_png),
            )
        started = time.time()
        raw = call_vlm(messages, cfg)
        vlm_seconds = time.time() - started
        html, _ = repair_css_units(extract_html(raw))
        html = normalise_html(html, width, height, str(canvas.get("background") or ""))
        html_path = out_dir / f"round{index}.html"
        html_path.write_text(html, encoding="utf-8")
        render_png = out_dir / f"round{index}_browser.png"
        info = render_html(html_path, render_png, width, height)
        metrics = score_pair(ref_path, render_png)
        entry = {
            "round": index,
            "html": str(html_path),
            "browser_png": str(render_png),
            "vlm_seconds": round(vlm_seconds, 2),
            "total_seconds": round(time.time() - started, 2),
            "html_chars": len(html),
            "console_errors": info["console_errors"],
            "metrics": metrics,
            "accepted": False,
        }
        usable = "<html" in html.lower() and len(html) > 400 and "error" not in metrics
        if usable and (best is None or metrics["within30"] > best["metrics"]["within30"]):
            entry["accepted"] = True
            best = entry
        rounds_report.append(entry)
        previous_png = render_png
        print(
            "[vlm ] round %d  chars=%d  vlm=%.1fs  w30=%.2f w15=%.2f mean=%.3f%s"
            % (
                index,
                len(html),
                vlm_seconds,
                metrics.get("within30", 0),
                metrics.get("within15", 0),
                metrics.get("mean", 0),
                "" if entry["accepted"] else "  (未采纳)",
            )
        )

    if best is None:
        raise RuntimeError("两轮都没产出可渲染的 HTML")
    final_html = out_dir / "final.html"
    shutil.copyfile(best["html"], final_html)
    return {"final_html": str(final_html), "winner_round": best["round"], "rounds": rounds_report}


# ── 阶段三：双端发射 ────────────────────────────────────────────────────────


def _run(cmd: list[str], *, cwd: Path, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def emit_dom(html_path: Path, run_dir: Path, *, tool: str) -> dict:
    """用现有生产入口把 HTML 送进 `--route dom`（不改任何编译器代码）。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "src.main",
        "--url",
        html_path.resolve().as_uri(),
        "--route",
        "dom",
        "--tool",
        tool,
        "--output-dir",
        str(run_dir),
    ]
    started = time.time()
    result = _run(cmd, cwd=PROJECT_ROOT)
    return {
        "command": " ".join(cmd[1:]),
        "exit": result.returncode,
        "seconds": round(time.time() - started, 2),
        "stdout_tail": (result.stdout or "").strip().splitlines()[-6:],
        "stderr_tail": (result.stderr or "").strip().splitlines()[-4:],
    }


def export_figma(run_dir: Path, *, timeout: int = 300) -> dict:
    """把已发射的设计稿导出成 PNG 并同口径打分（复用 figma_replay.py）。"""
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "figma_replay.py"),
        "--out",
        str(run_dir),
        "--design",
        "12_design.json",
        "--readback-depth",
        "8",
        "--timeout",
        str(timeout),
        "--no-font-report",
        "--no-roundtrip",
    ]
    started = time.time()
    result = _run(cmd, cwd=PROJECT_ROOT, timeout=timeout + 300)
    export_png = run_dir / "figma_render.png"
    return {
        "exit": result.returncode,
        "seconds": round(time.time() - started, 2),
        "export_png": str(export_png) if export_png.is_file() else None,
        "stdout_tail": (result.stdout or "").strip().splitlines()[-8:],
        "stderr_tail": (result.stderr or "").strip().splitlines()[-4:],
    }


def count_native_controls(design_path: Path) -> dict:
    """Axure/Figma 侧的原生交互控件统计（HTML 语义带来的净增量）。"""
    if not design_path.is_file():
        return {}
    design = json.loads(design_path.read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for element in design.get("elements") or []:
        kind = str(element.get("type") or "").lower()
        if kind in {"button", "input"}:
            counts[kind] = counts.get(kind, 0) + 1
    return counts


def emit_axure(html_path: Path, out_root: Path) -> dict:
    """Axure：两次独立运行 + 逐字节比对（等价 `--generate-twice`）。"""
    first = emit_dom(html_path, out_root / "ax1", tool="axure")
    second = emit_dom(html_path, out_root / "ax2", tool="axure")
    a = out_root / "ax1" / "prototype.rp"
    b = out_root / "ax2" / "prototype.rp"
    digest_a = hashlib.sha256(a.read_bytes()).hexdigest() if a.is_file() else ""
    digest_b = hashlib.sha256(b.read_bytes()).hexdigest() if b.is_file() else ""
    evidence_path = out_root / "ax1" / "axure_evidence.json"
    evidence = (
        json.loads(evidence_path.read_text(encoding="utf-8"))
        if evidence_path.is_file()
        else {}
    )
    return {
        "runs": [first, second],
        "identical": bool(digest_a) and digest_a == digest_b,
        "sha256": digest_a,
        "size": a.stat().st_size if a.is_file() else 0,
        "self_check": (evidence.get("self_check") or {}).get("ok"),
        "integrity": (evidence.get("integrity") or {}).get("ok"),
        "comparison": (evidence.get("comparison") or {}).get("ok"),
        "content_mismatches": (evidence.get("comparison") or {}).get("content_mismatches"),
        "pages": (evidence.get("inspection") or {}).get("page_count"),
        "widgets": (evidence.get("comparison") or {}).get("widget_count"),
        "assets": (evidence.get("inspection") or {}).get("asset_count"),
        "native_controls": count_native_controls(out_root / "ax1" / "12_design.json"),
    }


# ── 编排 ────────────────────────────────────────────────────────────────────


def run_once(
    image_path: Path,
    out_dir: Path,
    *,
    rounds: int,
    emit: set[str],
    cfg,
    resume: bool = False,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    if resume:
        # 复用已产出的 pack + final.html，只补发射与打分：VLM 那几分钟不重跑。
        pack_path = out_dir / "grounding_pack.json"
        report_path = out_dir / "hybrid_report.json"
        final_html_path = out_dir / "final.html"
        if pack_path.is_file() and report_path.is_file() and final_html_path.is_file():
            print(f"[pack ] resume：复用 {pack_path.name} 与 final.html")
            previous = json.loads(report_path.read_text(encoding="utf-8"))
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
            composition = previous["composition"]
            return _emit_phase(
                image_path, out_dir, pack, composition, previous, emit, started
            )
        print("[pack ] resume 失败：缺 pack/final.html，改为完整跑一遍")
    print(f"[pack ] {image_path} -> {out_dir}")
    pack = build_grounding_pack(image_path, out_dir)
    print(
        "[pack ] %.2fs  ocr=%d regions=%d assets=%d"
        % (
            pack["meta"]["perception_seconds"],
            pack["meta"]["ocr_count"],
            pack["meta"]["region_count"],
            pack["meta"]["asset_count"],
        )
    )
    composition = compose_html(pack, image_path, out_dir, rounds=rounds, cfg=cfg)
    result: dict[str, Any] = {
        "schema_version": "hybrid-prototype/1.0",
        "image": str(image_path),
        "out": str(out_dir),
        "pack": pack["meta"],
        "composition": composition,
        "total_seconds": round(time.time() - started, 2),
        "emit": {},
    }
    return _emit_phase(image_path, out_dir, pack, composition, result, emit, started)


def _emit_phase(
    image_path: Path,
    out_dir: Path,
    pack: dict,
    composition: dict,
    result: dict,
    emit: set[str],
    started: float,
) -> dict:
    final_html = Path(composition["final_html"])
    result.setdefault("emit", {})
    if "figma" in emit:
        run_dir = out_dir / "run_figma"
        result["emit"]["dom_figma"] = emit_dom(final_html, run_dir, tool="figma")
        export = export_figma(run_dir)
        result["emit"]["figma_export"] = export
        # 胜出稿的渲染图必须从记录里取：Round 1 有重试时文件名是 r1a1/r1a2，
        # 按 "round{n}_browser.png" 拼路径会取不到（resume 时踩过一次）。
        accepted = [e for e in composition.get("rounds") or [] if e.get("accepted")]
        ref_render = (
            Path(accepted[0]["browser_png"])
            if accepted
            else out_dir / f"round{composition['winner_round']}_browser.png"
        )
        if export.get("export_png"):
            result["emit"]["figma_vs_browser"] = score_pair(ref_render, Path(export["export_png"]))
            result["emit"]["figma_vs_ref"] = score_pair(image_path, Path(export["export_png"]))
            _side_by_side(ref_render, Path(export["export_png"]), out_dir / "figma_pair.png")
    if "axure" in emit:
        result["emit"]["axure"] = emit_axure(final_html, out_dir)
    result["total_seconds"] = round(time.time() - started, 2)
    (out_dir / "hybrid_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="混合路线最小原型")
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--rounds", type=int, default=2, choices=[1, 2])
    parser.add_argument(
        "--attempts", type=int, default=2, help="Round 1 的重试次数（默认 2，取较好的一份）"
    )
    parser.add_argument("--resume", action="store_true", help="复用已有 pack/final.html，只补发射")
    parser.add_argument(
        "--emit",
        default="figma,axure",
        help="逗号分隔：figma / axure / none",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    global ROUND1_ATTEMPTS
    args = _parser().parse_args(argv)
    ROUND1_ATTEMPTS = max(1, int(args.attempts))
    from src.config import load_config

    cfg = load_config()
    emit = {item.strip() for item in str(args.emit).split(",") if item.strip() and item != "none"}
    try:
        report = run_once(
            args.image, args.out, rounds=args.rounds, emit=emit, cfg=cfg, resume=args.resume
        )
    except Exception as exc:  # noqa: BLE001 - 原型失败要能看到原因
        print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    composition = report["composition"]
    print(
        "[done] winner=round%s  total=%.1fs  report=%s"
        % (
            composition["winner_round"],
            report["total_seconds"],
            args.out / "hybrid_report.json",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
