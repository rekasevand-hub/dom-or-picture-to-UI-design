# -*- coding: utf-8 -*-
"""computed style → DesignSpec 样式字段的解析/归一。"""

from __future__ import annotations

import re

from src.app import tuning

# 注意：本模块的"经验阈值"（透明度下限、投影层数上限）在 `src/app/tuning.py`
# 单一定义（env 可覆盖），调用时读；这里只留真正的结构常量。

# computed 字体栈长度上限：超长的（多为站点自定义堆叠）不值得写进 DesignSpec
_MAX_FONT_FAMILY_LEN = 300

_RGB_RE = re.compile(
    r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)"
)


def parse_css_rgb(value) -> tuple[int, int, int, float] | None:
    """解析 computed style 的 rgb()/rgba()，返回 (r, g, b, alpha)；无法解析返回 None。"""
    m = _RGB_RE.match((value or "").strip().lower())
    if not m:
        return None
    return (
        int(m.group(1)),
        int(m.group(2)),
        int(m.group(3)),
        float(m.group(4)) if m.group(4) is not None else 1.0,
    )


def paints_color(value) -> bool:
    """该 computed 颜色是否真的会画出来（透明/无法解析/极淡都不算）。"""
    rgba = parse_css_rgb(value)
    return bool(rgba and rgba[3] > tuning.MIN_PAINT_ALPHA)


def _hex_to_rgb(hex_color) -> tuple[int, int, int] | None:
    text = (hex_color or "").strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        return None


def css_color_to_hex(value, bg: str | None = None) -> str | None:
    """把 computed style 的 rgb()/rgba() 转成 #RRGGBB；透明/无法解析返回 None。

    alpha<1 且给了 bg（实心底色 #RRGGBB，一般取节点背后的实心背景）时按 alpha
    合成成实心 hex：浏览器是把半透明文字/底色画在背后图层上的，而直出稿只有实心
    hex，不合成就会把 rgba(0,0,0,.65) 这类正文判成透明、回退成纯黑（比原 UI 更黑）。
    未给 bg 时保留旧行为：alpha<1 一律返回 None。
    """
    rgba = parse_css_rgb(value)
    if rgba is None:
        return None
    r, g, b, alpha = rgba
    if alpha < 0.99:
        base = _hex_to_rgb(bg)
        if base is None:
            return None
        r = int(alpha * r + (1 - alpha) * base[0] + 0.5)
        g = int(alpha * g + (1 - alpha) * base[1] + 0.5)
        b = int(alpha * b + (1 - alpha) * base[2] + 0.5)
    return "#%02x%02x%02x" % (r, g, b)


def css_px(value) -> int | None:
    """解析 computed style 的 px 数值，如 '14px' -> 14；非数值返回 None。"""
    text = (value or "").strip().lower()
    m = re.match(r"^([\d.]+)px$", text)
    if not m:
        return None
    return int(float(m.group(1)))


def css_px_float(value) -> float | None:
    """解析可为小数/负数的 px（letter-spacing 允许 -0.2px、0.5px）；非 px 返回 None。"""
    text = (value or "").strip().lower()
    m = re.match(r"^(-?[\d.]+)px$", text)
    if not m:
        return None
    return float(m.group(1))


#: `border-radius` 超过这个值就理解为"想画满圆"（Chromium 对 50% 的 used value
#: 是 3.35544e+07px = 2^25）。落地时按 `min(w, h) / 2` 钳位。
RADIUS_FULL_SENTINEL = 1_000_000


def parse_border_radius(value, box=None) -> tuple[int, list[int] | None] | None:
    """computed `border-radius` → (标量半径, 四角 [tl,tr,br,bl] 或 None)。

    CSS 简写最多四值，顺序 tl/tr/br/bl（"4px 4px 0 0" = 上圆下直角）。旧实现用
    `css_px` 只认单值，遇到四值简写整条返回 None —— 页面上"顶部圆角卡片/标签页"
    的圆角因此被整块丢掉（Figma 与 SVG 两端都画成直角）。这里把四角解出来：均匀时
    仍回标量（老产物逐字节不变），只有真的非均匀才回四角列表。斜杠语法（椭圆角）
    与百分比不表达，返回 None（两端都不支持）。
    """
    text = (value or "").strip().lower()
    if not text or "/" in text:
        return None
    parts = [p for p in re.split(r"\s+", text) if p]
    if not 1 <= len(parts) <= 4:
        return None
    width, height = (int(box[0] or 0), int(box[1] or 0)) if box else (0, 0)
    short_side = min(width, height) if width and height else 0
    nums: list[int] = []
    for part in parts:
        # 百分比圆角（`border-radius: 50%`，纯 CSS 圆形头像/徽章）：
        # computed 值就是 `50%` 本身，旧实现判非法直接丢 → 圆变直角。
        # 按盒子短边换算成 px，与 `3.35544e+07px` 哨兵共用同一套钳位边界。
        pct_match = re.match(r"^([\d.]+)%$", part)
        if pct_match:
            pct = float(pct_match.group(1))
            if short_side > 0:
                nums.append(int(round(short_side * pct / 100.0)))
            else:
                nums.append(RADIUS_FULL_SENTINEL if pct >= 50 else 0)
            continue
        # computed 值都是 px（"14px" / "14px 14px 0px 0px"）；裸 0 是 CSS 简写的
        # 合法写法（手写 IR 会遇到），只放行这一种无单位形式。
        # Chromium 对 `rounded-full` / `border-radius: 50%` / `calc(infinity*1px)`
        # 的 computed 值是 `3.35544e+07px`——带科学计数法。旧正则只认 `[\d.]`，
        # 这种值直接判非法 → **全站 rounded-full 变直角**（胶囊按钮、头像框、
        # 圆形图标无一幸免）。这里放行指数形式，并把超大值先收成一个哨兵，
        # 交给 `build_style` 按盒子短边钳位。
        m = re.match(r"^([\d.]+(?:e[+-]?\d+)?)(px)?$", part.lower())
        if not m or (m.group(2) is None and float(m.group(1)) != 0):
            return None
        value = float(m.group(1))
        if value >= RADIUS_FULL_SENTINEL:
            nums.append(RADIUS_FULL_SENTINEL)
        else:
            nums.append(int(round(value)))
    if len(nums) == 1:
        corners = nums * 4
    elif len(nums) == 2:
        corners = [nums[0], nums[1], nums[0], nums[1]]
    elif len(nums) == 3:
        corners = [nums[0], nums[1], nums[2], nums[1]]
    else:
        corners = list(nums)
    corners = [max(0, c) for c in corners]
    uniform = max(corners)
    if uniform <= 0:
        return None
    if len(set(corners)) == 1:
        return uniform, None
    return uniform, corners


def parse_opacity(value) -> float | None:
    """computed opacity → 0..1 的浮点；缺省 1 / 非法值返回 None（不写字段）。"""
    try:
        op = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if 0.0 < op < 1.0:
        return round(op, 3)
    return None


def css_font_weight(value) -> str | None:
    """把 computed fontWeight 归一到 normal/bold。"""
    text = (value or "").strip().lower()
    if text in ("bold", "bolder"):
        return "bold"
    if text in ("normal", "lighter"):
        return "normal"
    try:
        return "bold" if int(float(text)) >= 600 else "normal"
    except (TypeError, ValueError):
        return None


def css_font_weight_value(value) -> int | None:
    text = (value or "").strip().lower()
    if text in {"normal", "regular"}:
        return 400
    if text in {"bold", "bolder"}:
        return 700
    try:
        weight = int(round(float(text)))
    except (TypeError, ValueError):
        return None
    return weight if 1 <= weight <= 1000 else None


def css_font_family(value) -> str | None:
    """归一 computed fontFamily：压空白、去掉 XML 不安全的字符；无效返回 None。

    SVG/Figma 输出把字体栈原样写进属性，所以这里必须挡掉 < > & 这类会破坏
    标记的字符，并限制长度（computed 字体栈通常 <200 字符）。
    """
    text = re.sub(r"\s+", " ", (value or "").strip())
    if not text or len(text) > _MAX_FONT_FAMILY_LEN:
        return None
    if any(ch in text for ch in "<>&"):
        return None
    return text


# computed box-shadow 里的长度值（px，可为负）与颜色
_SHADOW_LEN_RE = re.compile(r"(-?[\d.]+)px")
_SHADOW_FUNC_RE = re.compile(r"rgba?\([^)]*\)")
_SHADOW_HEX_RE = re.compile(r"#([0-9a-fA-F]{3,8})")


def _split_shadow_layers(text: str) -> list[str]:
    """按顶层逗号切分多层投影——逗号也会出现在 rgba(...) 里，要跳过括号内部。"""
    layers, depth, buf = [], 0, []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            layers.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    layers.append("".join(buf))
    return [s.strip() for s in layers if s.strip()]


def _parse_shadow_color(token: str) -> tuple[str, float] | None:
    """投影颜色 → (#rrggbb, alpha)；解析不了返回 None。"""
    rgba = parse_css_rgb(token)
    if rgba is not None:
        return "#%02x%02x%02x" % rgba[:3], rgba[3]
    m = _SHADOW_HEX_RE.match((token or "").strip())
    if not m:
        return None
    digits = m.group(1)
    if len(digits) == 3:
        digits = "".join(c * 2 for c in digits)
    if len(digits) == 8:  # #RRGGBBAA
        return ("#" + digits[:6].lower(), int(digits[6:8], 16) / 255.0)
    if len(digits) == 6:
        return "#" + digits.lower(), 1.0
    return None


def parse_box_shadow(value) -> list[dict]:
    """computed `box-shadow` → 结构化投影列表（DesignSpec `style.shadows`）。

    直出端原先完全不采投影，antd 固定列的“滚动阴影”（`rgba(0,0,0,.15) -6px 0 6px -4px`）
    与表格卡片的 `rgb(234,234,234) 1px 1px 2px 2px` 因此一直缺失——截图里表格左右缘
    那几条 2~4px 渐变竖线在直出稿里没有。输出端据此绘制：SVG 用 rect + feGaussianBlur，
    Figma 用 DROP_SHADOW 效果。

    内阴影（`inset`）在 v2.7.0 起**保留**并打 `inset: True`：Figma 侧映射成
    `INNER_SHADOW`（t10 `议价` 徽章的双重内框就靠它），SVG 侧仍按不支持跳过。
    非内阴影的字典**不多写** `inset` 键，老产物逐字节不变。
    模糊与扩散都为 0 且没有偏移的层完全被自身盖住，也跳过。
    返回 [{"dx","dy","blur","spread","color","alpha"[,"inset"]}...]。
    """
    if not value:
        return []
    shadows: list[dict] = []
    for layer in _split_shadow_layers(str(value)):
        inset = "inset" in layer.lower().split()
        color, rest = None, layer
        m = _SHADOW_FUNC_RE.search(layer) or _SHADOW_HEX_RE.search(layer)
        if m:
            color = _parse_shadow_color(m.group(0))
            rest = layer[: m.start()] + " " + layer[m.end() :]
        lengths = [float(v) for v in _SHADOW_LEN_RE.findall(rest)]
        dx = lengths[0] if len(lengths) > 0 else 0.0
        dy = lengths[1] if len(lengths) > 1 else 0.0
        blur = lengths[2] if len(lengths) > 2 else 0.0
        spread = lengths[3] if len(lengths) > 3 else 0.0
        hex_color, alpha = color or ("#000000", 1.0)
        if alpha < tuning.MIN_PAINT_ALPHA:
            continue
        if blur <= 0 and spread <= 0 and dx == 0 and dy == 0:
            continue
        shadows.append(
            {
                "dx": round(dx, 2),
                "dy": round(dy, 2),
                "blur": round(blur, 2),
                "spread": round(spread, 2),
                "color": hex_color,
                "alpha": round(alpha, 3),
                **({"inset": True} if inset else {}),
            }
        )
        if len(shadows) >= tuning.MAX_SHADOWS:
            break
    return shadows


_GRADIENT_STOP_RE = re.compile(
    r"(#[0-9a-fA-F]{3,8}|rgba?\([^)]*\)|transparent)\s*([-+]?\d*\.?\d+%)?",
    re.IGNORECASE,
)
#: 渐变函数头。`repeating-` 前缀保留旧行为（按单层解析），只是不再让它把整串
#: 多图层当成一个函数体。
_GRADIENT_FN_RE = re.compile(r"^(repeating-)?(linear|radial)-gradient\(", re.IGNORECASE)
_RGBA_PARTS_RE = re.compile(
    r"rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*(?:,\s*([\d.]+%?)\s*)?\)",
    re.IGNORECASE,
)


def split_css_layers(value) -> list[str]:
    """按**顶层**逗号切分 CSS 多图层值（`background-image` / `background-size`…）。

    括号里的逗号是函数参数（`gradient(45deg, a, b)`、`rgba(0,0,0,0)`），不能当分隔符。
    旧实现用贪婪 `.*` 抓 `(linear|radial)-gradient\\((...)\\)`，于是
    `linear-gradient(A), linear-gradient(B)` 会被整个塞进一个函数体：
    两层渐变被拼成一层，`transparent` 停靠点又被丢掉，剩下的两个同色停靠点
    就折叠成了"满盒纯色"——p4 的下拉框深灰块就是这么来的。
    """
    text = str(value or "")
    layers: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            layers.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        layers.append(tail)
    return [layer for layer in layers if layer]


def _gradient_stop_color(value) -> tuple[str, float] | None:
    """渐变的单个停靠点颜色 → `(css 颜色串, alpha)`。

    半透明停靠点必须**保留**，不能像 `_paint_hex` 那样直接丢掉：透明端点是
    "三角形箭头 / 渐隐遮罩" 这类写法的全部信息量，丢了就等于把两层透明三角
    折叠成一块实心色。输出用 3/6 位十六进制（不透明）或 `rgba(...)`（带 alpha）
    ——这两个形态 Figma 插件的 `hexToRgb()` / `cssColorAlpha()` 都认，
    不需要动 `figma_bridge/code.js`。
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.lower() == "transparent":
        return ("rgba(0, 0, 0, 0)", 0.0)
    hex_color = _paint_hex(text)
    if hex_color:
        return (hex_color, 1.0)
    parts = _RGBA_PARTS_RE.match(text)
    if not parts:
        return None
    red, green, blue = (int(round(float(parts.group(i)))) for i in (1, 2, 3))
    raw_alpha = parts.group(4)
    if raw_alpha is None:
        alpha = 1.0
    elif raw_alpha.endswith("%"):
        alpha = float(raw_alpha[:-1]) / 100.0
    else:
        alpha = float(raw_alpha)
    alpha = max(0.0, min(1.0, alpha))
    if alpha >= 0.99:
        return ("#%02x%02x%02x" % (red, green, blue), 1.0)
    return ("rgba(%d, %d, %d, %.3f)" % (red, green, blue, alpha), alpha)


_INTERP_RE = re.compile(
    r"\s+in\s+(?:srgb-linear|srgb|display-p3|a98-rgb|prophoto-rgb|rec2020|lab|lch|oklab|oklch|hsl|hwb)"
    r"(?:\s+(?:shorter|longer|increasing|decreasing)\s+hue)?",
    re.IGNORECASE,
)


def _strip_color_interpolation(css: str) -> str:
    """剥掉渐变函数里的 `in <color-space> [<hue-method> hue]` 修饰。

    只改插值空间关键字，不动角度、色标与括号结构；`url()`/`color-mix()` 之类
    不受影响。没有该修饰时原样返回（老产物逐字节不变）。
    """
    text = str(css or "")
    if " in " not in text.lower():
        return text
    return _INTERP_RE.sub("", text)


def parse_css_gradient(css):
    """`linear-gradient(...)` / `radial-gradient(...)` → 结构化的渐变描述。

    只做**确定性**解析：颜色 + 停靠点 + 角度，认不出来的（`color-mix()`、
    锥形渐变、带 `in oklch` 的插值）一律返回 None，由调用方决定退回位图或纯色。

    **多图层**（`background-image: g1, g2`）只取最上面那一层（CSS 列表首项在最上），
    层数与每层是否含透明端点写进 `layerCount` / `transparentLayers`：单色渐变表达不了
    叠层，但调用方需要知道"这是一叠透明三角"从而别拿它铺满整个盒子。

    角度口径：CSS 以「向上」为 0°、顺时针为正，`cssAngle` 存这个值，SVG 按它算
    x1/y1/x2/y2 的方向向量。`angle` 是 **Figma 口径**——真机标定（2026-11-21，
    120×120 方块三停靠点扫角：`rendered = (90 − angle) mod 360`），所以要给
    Figma 的值是 `90 − cssAngle`。两端各拿各的，不靠各自猜。
    """
    body = str(css or "").strip()
    if not body or "color-mix(" in body.lower():
        return None
    # CSS Color 4 的色彩插值修饰：`linear-gradient(in oklab, …)`、
    # `to right in oklch shorter hue`。色标本身已经是 `rgb()`/hex，插值空间只
    # 影响中间过渡色，因此**直接剥掉修饰语**复用现有通道即可。
    # Tailwind v4 的 `bg-linear-to-*` 一律编译成带 `in oklab` 的形式——不剥就是
    # 全站渐变（跨境电商首页的分隔线、渐变按钮、角标底）一条都进不来。
    body = _strip_color_interpolation(body)
    layers = split_css_layers(body)
    gradient_layers = [layer for layer in layers if _GRADIENT_FN_RE.match(layer)]
    if not gradient_layers:
        return None
    head = gradient_layers[0]
    open_at = head.index("(")
    close_at = head.rindex(")")
    kind = "radial" if "radial-" in head[:open_at].lower() else "linear"
    inside = head[open_at + 1 : close_at]

    stops = []
    transparent_layers = []
    for layer in gradient_layers:
        layer_open, layer_close = layer.index("("), layer.rindex(")")
        layer_inside = layer[layer_open + 1 : layer_close]
        transparent_layers.append(_gradient_layer_has_transparent(layer_inside))

    for color, offset in _GRADIENT_STOP_RE.findall(inside):
        resolved = _gradient_stop_color(color)
        if resolved is None:
            continue
        stop = {"color": resolved[0]}
        if offset:
            try:
                stop["offset"] = round(float(offset.rstrip("%")) / 100.0, 4)
            except ValueError:
                pass
        stops.append(stop)
    if len(stops) < 2:
        return None
    # 没写位置的停靠点按 CSS 规则均分（首尾贴边），否则 Figma 端会全挤在 0。
    for index, stop in enumerate(stops):
        if "offset" not in stop:
            stop["offset"] = round(index / (len(stops) - 1), 4)
    angle_match = re.search(r"([-+]?\d*\.?\d+)deg", inside)
    if angle_match:
        css_angle = float(angle_match.group(1))
    else:
        # 关键字方向（`to right` / `to bottom right`…）：CSS 以「向上」为 0°、顺时针
        # 为正，所以 to right = 90°、to bottom = 180°。缺省（只有颜色）是 to bottom。
        css_angle = 180.0
        for words, degrees in (
            ("to top left", 315.0),
            ("to left top", 315.0),
            ("to top right", 45.0),
            ("to right top", 45.0),
            ("to bottom left", 225.0),
            ("to left bottom", 225.0),
            ("to bottom right", 135.0),
            ("to right bottom", 135.0),
            ("to top", 0.0),
            ("to right", 90.0),
            ("to bottom", 180.0),
            ("to left", 270.0),
        ):
            if words in inside.lower():
                css_angle = degrees
                break
    return {
        "type": kind,
        "cssAngle": css_angle,
        "angle": round((90.0 - css_angle) % 360.0, 2),
        "stops": [stop["color"] for stop in stops],
        "detailedStops": stops,
        "css": body,
        "layerCount": len(gradient_layers),
        "transparentLayers": transparent_layers,
    }


def _gradient_layer_has_transparent(inside: str) -> bool:
    """这一层渐变里是否有"完全透明"的端点（含 `transparent` 关键字）。"""
    for color, _offset in _GRADIENT_STOP_RE.findall(str(inside or "")):
        resolved = _gradient_stop_color(color)
        if resolved is not None and resolved[1] <= 0.01:
            return True
    return False


def _stop_alpha(color) -> float:
    """单个渐变停靠点的不透明度（rgb()/rgba()/3·6·8 位 hex 都认）。"""
    rgba = parse_css_rgb(color)
    if rgba is not None:
        return float(rgba[3])
    match = re.match(r"^#([0-9a-fA-F]{8})$", str(color or "").strip())
    if match:
        return int(match.group(1)[6:8], 16) / 255.0
    return 1.0


def composite_gradient_over_base(gradient: dict, base_hex: str | None) -> dict:
    """把「渐变压在纯色底之上」合成成一条不透明渐变。

    Figma 的节点**只有一层 fills**：插件看到 `gradient` 就 `node.fills = [gradient]`，
    纯色底被整条丢掉。而 CSS 里最常见的写法正是
    `background: radial-gradient(..., transparent 33%), #f8faff`——渐变终点是
    **透明**，于是 Figma 端那块区域直接露出画布白（t8 顶栏整条暖白渐变消失，
    2544 宽下 4.4 万像素全错）。

    这里按 CSS 的图层语义预合成：每个半透明停靠点按自身 alpha 与底色混合，
    合成后 alpha=1。单层不透明渐变原样返回（逐字节不变）。
    """
    if not isinstance(gradient, dict):
        return gradient
    detailed = gradient.get("detailedStops")
    if not isinstance(detailed, list) or not detailed:
        return gradient
    if _hex_to_rgb(base_hex) is None:
        return gradient
    out_stops = []
    changed = False
    for stop in detailed:
        if not isinstance(stop, dict):
            out_stops.append(stop)
            continue
        color = stop.get("color")
        if _stop_alpha(color) < 0.999:
            composited = _paint_hex(color, base_hex)
            if composited:
                stop = {**stop, "color": composited}
                changed = True
        out_stops.append(stop)
    if not changed:
        return gradient
    return {
        **gradient,
        "detailedStops": out_stops,
        "stops": [str(stop.get("color")) for stop in out_stops],
        "compositedOver": base_hex,
    }


#: 小尺寸背景渐变（下拉三角箭头这类）判定：显式 px 尺寸 + 不重复 + 两个方向都不
#: 超过宿主盒子的这个比例，就当装饰。`7px 7px` 铺进 472×52 是铁证。
DECORATIVE_GRADIENT_SIZE_RATIO = 0.35
_PX_SIZE_RE = re.compile(r"^([\d.]+)px(?:\s+([\d.]+)px)?$", re.IGNORECASE)


def gradient_is_decorative(
    gradient,
    size=None,
    repeat=None,
    width=None,
    height=None,
) -> bool:
    """这层渐变是否只是"装饰性小图案"，不得当成整盒填充。

    三条通用判据，都不看页面语义：
    1) **显式小尺寸不重复**：`background-size` 是 px 值、`no-repeat`，且宽高都不超过
       宿主盒的 35%——CSS 三角箭头、勾选点、圆点这类装饰都是这么写的；
    2) **平铺纹理**：`background-size` 是 px 值且**重复**（`repeat`/`repeat-x`/`repeat-y`
       或默认值），且小于宿主盒的一边——点阵星图、条纹、网格纸都是这么写的。单层
       `radial-gradient` 只能"铺满整盒一次"，照实发射就等于把几百个点糊成一团柔光
       （t9 `.stars` 140×110 点阵 → 整块惨白雾团）；
    3) **多层全透明端点叠层**：≥2 层渐变且每层都带一个完全透明的端点。单色渐变
       表达不了叠层，照实铺满就等于把透明区域涂成实心色（p4 深灰下拉框）。

    `parse_css_gradient`、`build_style`、`visual_assets` 三处共用这一份判据，
    避免"解析端认装饰、发射端不认"的口径分裂。
    """
    if not isinstance(gradient, dict):
        return False
    try:
        box_w, box_h = float(width or 0), float(height or 0)
    except (TypeError, ValueError):
        box_w, box_h = 0.0, 0.0
    if box_w > 0 and box_h > 0:
        match = _PX_SIZE_RE.match(str(size or "").strip())
        if match:
            size_w = float(match.group(1))
            size_h = float(match.group(2) or match.group(1))
            repeat_text = str(repeat or "").lower()
            if "no-repeat" in repeat_text:
                if (
                    size_w <= box_w * DECORATIVE_GRADIENT_SIZE_RATIO
                    and size_h <= box_h * DECORATIVE_GRADIENT_SIZE_RATIO
                ):
                    return True
            elif size_w > 0 and size_h > 0:
                # 平铺纹理：瓦片比盒子小 → 铺满必然把"点/条"糊成"整块渐变"。
                if size_w < box_w * 0.9 or size_h < box_h * 0.9:
                    return True
    layers = int(gradient.get("layerCount") or 1)
    transparent = gradient.get("transparentLayers") or []
    return bool(
        layers >= 2 and transparent and all(bool(flag) for flag in transparent)
    )


def _paint_hex(value, bg: str | None = None) -> str | None:
    """CSS 颜色（#rgb / #rrggbb / #rrggbbaa / rgb() / rgba()）→ #RRGGBB。

    `css_color_to_hex` 只认 rgb()/rgba()（computed style 的产物），而**手写的 CSS
    源码**（渐变里最常见）用的是十六进制。这里补上十六进制那一半，8 位的按 alpha
    在给定底色上合成——渐变停靠点常常带透明度。
    """
    text = str(value or "").strip()
    match = re.match(r"^#([0-9a-fA-F]{3,8})$", text)
    if not match:
        return css_color_to_hex(text, bg=bg)
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    if len(digits) == 6:
        return "#" + digits.lower()
    if len(digits) == 8:
        alpha = int(digits[6:8], 16) / 255.0
        rgb = [int(digits[i:i + 2], 16) for i in (0, 2, 4)]
        base = _hex_to_rgb(bg)
        if base is not None and alpha < 0.99:
            rgb = [
                int(alpha * channel + (1 - alpha) * base[i] + 0.5)
                for i, channel in enumerate(rgb)
            ]
        elif alpha < 0.99:
            return None
        return "#%02x%02x%02x" % tuple(rgb)
    return None


def build_style(
    bg=None,
    page_bg=None,
    color=None,
    fontSize=None,
    fontWeight=None,
    borderRadius=None,
    borderColor=None,
    borderWidth=None,
    fontFamily=None,
    boxShadow=None,
    textShadow=None,
    letterSpacing=None,
    opacity=None,
    lineHeight=None,
    textAlign=None,
    whiteSpace=None,
    lineClamp=None,
    keep_page_color: bool = False,
    bg_under: str | None = None,
    borderStyle=None,
    textDecoration=None,
    bgPaint=None,
    bg_size=None,
    bg_repeat=None,
    box=None,
) -> dict:
    """把原始 CSS 值归一成 DesignSpec style 字段（透明/缺失不写）。

    borderColor/borderWidth 必须成对有效才写：computed borderColor 在无边框时
    也会是 rgb(0,0,0) 之类的默认色，单独判断 color 会误加黑边。
    fontFamily 只由带可见文本的节点传入（输出端只给文本用），压成单行后原样保留，
    供 SVG 文本按页面字体栈渲染——缺省时输出端用通用系统字体栈兜底。
    默认把等于页面背景的填色当“网格原生白底”省掉；
    当该节点被一个非页面背景的祖先覆盖时，白底是“叠在灰底上的白卡”，
    设 keep_page_color=True 以保留 fillColor。
    bg_under 是本节点背后的实心底色（#RRGGBB，由调用方按祖先图层算好）；半透明的
    fillColor/textColor 按它 alpha 合成成实心 hex，缺省时退回页面底色/白。
    """
    style: dict = {}
    page_hex = css_color_to_hex(page_bg)
    under_hex = bg_under or page_hex or "#ffffff"
    bg_rgba = parse_css_rgb(bg) if paints_color(bg) else None
    bg_hex = css_color_to_hex(bg, bg=under_hex) if paints_color(bg) else None
    if bg_rgba is not None and 0.01 <= bg_rgba[3] < 0.99:
        # 半透明底**不能压平成合成色**：`rgba(22,24,25,.78)` 一旦按页底色合成成
        # `#47494a` 实色，底下的目录文字就被整片盖死（t3 底栏 30+ 条链接消失）。
        # 插件端 `hexToRgb` 认 `rgba()`、`cssColorAlpha` 从同一串里取 alpha，
        # 所以这里直接下发原色 + 原 alpha，Figma 端落成带透明度的 SOLID paint。
        r, g, b, alpha = bg_rgba
        style["fillColor"] = "rgba(%d, %d, %d, %s)" % (
            r,
            g,
            b,
            ("%.3f" % alpha).rstrip("0").rstrip("."),
        )
        style["fillAlpha"] = round(alpha, 3)
    elif bg_hex and (bg_hex != page_hex or (keep_page_color and page_hex)):
        style["fillColor"] = bg_hex
    if paints_color(color):
        # 文字画在自身底色上（自身透明则落在背后底色上），半透明色按它合成实心
        color_hex = css_color_to_hex(color, bg=bg_hex or under_hex)
        if color_hex:
            style["textColor"] = color_hex
    fs = css_px(fontSize)
    if fs:
        style["fontSize"] = fs
    fw = css_font_weight(fontWeight)
    if fw:
        style["fontWeight"] = fw
    fw_value = css_font_weight_value(fontWeight)
    if fw_value is not None and fw_value not in {400, 700}:
        style["fontWeightValue"] = fw_value
    ff = css_font_family(fontFamily)
    if ff:
        style["fontFamily"] = ff
    shadows = parse_box_shadow(boxShadow)
    if shadows:
        style["shadows"] = shadows
    # `text-shadow` 与 `box-shadow` 是同一套 (dx,dy,blur,color) 解析，但**话事权不同**：
    # 前者画在字形上（随 TEXT 节点），后者画在盒子上（随矩形/容器）。必须分开存 ——
    # 文本元素自带底色时 `_text_paint_style` 会把盒子投影剥给容器，若两者混在
    # `shadows` 里，字形投影会被一起剥掉（t8 热榜 1/2/3 名就丢在这条路上）。
    text_shadows = parse_box_shadow(textShadow)
    if text_shadows:
        style["textShadows"] = text_shadows
    radius = parse_border_radius(borderRadius, box)
    if radius:
        radius_value = radius[0]
        corners = radius[1]
        box_w, box_h = (int(box[0] or 0), int(box[1] or 0)) if box else (0, 0)
        short_side = min(box_w, box_h) if box_w and box_h else 0
        if radius_value >= RADIUS_FULL_SENTINEL and short_side > 0:
            # 满圆哨兵：按短边一半落地，四角各自钳到不超过短边一半。
            radius_value = int(short_side // 2) or 1
            corners = [radius_value] * 4 if corners else None
        elif short_side > 0:
            radius_value = min(radius_value, int(short_side // 2) or radius_value)
            if corners:
                corners = [min(c, radius_value) for c in corners]
        style["borderRadius"] = radius_value
        if corners:
            style["borderRadiusCorners"] = corners
    border_hex = css_color_to_hex(borderColor)
    bw = css_px(borderWidth)
    if border_hex and bw:
        style["borderColor"] = border_hex
        style["borderWidth"] = bw
        border_style = str(borderStyle or "").strip().lower()
        if border_style in {"inset", "outset", "groove", "ridge"}:
            style["borderStyle"] = border_style
    # 排版/换行：lineHeight 是"这个盒子能放几行"的分母，textAlign 决定折行后
    # 各行怎么对齐，whiteSpace=nowrap / -webkit-line-clamp 是浏览器自己给的规则。
    lh = css_px(lineHeight)
    if lh:
        style["lineHeight"] = lh
    align = (textAlign or "").strip().lower()
    if align:
        style["textAlign"] = align
    if (whiteSpace or "").strip().lower() == "nowrap":
        style["whiteSpace"] = "nowrap"
    try:
        clamp = int(float(str(lineClamp).strip()))
    except (TypeError, ValueError):
        clamp = 0
    if clamp >= 1:
        style["maxLines"] = clamp
    # 字距：computed 常带 "normal"（不缺省时是 0），只有真的非零才写；px 原样透传
    # （可为负，Figma 用 PIXELS、SVG 用 letter-spacing，两端口径一致）。
    ls = css_px_float(letterSpacing)
    if ls is not None and abs(ls) >= 0.01:
        style["letterSpacing"] = round(ls, 2)
    # 装饰线：`text-decoration-line` 是逗号/空格分隔的多值（"underline line-through"）。
    # 只透传两端都能画的两类，其余（overline/blink）丢弃——否则会把不支持的取值
    # 一路带到发射端，插件 setTextDecoration 直接抛错。
    decoration = [
        token
        for token in str(textDecoration or "").replace(",", " ").split()
        if token in {"underline", "line-through"}
    ]
    if decoration:
        style["textDecoration"] = " ".join(decoration)
    # 渐变底：纯色 fillColor 只能是近似，卡片那种大面积渐变靠它还原不了。
    # 解析失败的（锥形/重复/插值语法）不写，调用方按纯色兜底并如实记账。
    gradient = parse_css_gradient(bgPaint)
    # 装饰性小图案（7×7 下拉三角箭头、多层透明三角）**不能**当整盒渐变：
    # 单色渐变表达不了叠层，铺满就把透明区域涂成实心色。这里直接丢弃，
    # 让元素只保留自己的纯色底（p4 的 #f8f8f8 + 边框）。
    if gradient is not None:
        width, height = (box or (0, 0))[:2]
        if gradient_is_decorative(gradient, bg_size, bg_repeat, width, height):
            gradient = None
    if gradient is not None:
        # 有真实底色时先把渐变按 CSS 图层语义压成不透明渐变：输出端只有一层
        # fills，渐变会顶掉底色，透明停靠点就露出画布白（t8 顶栏 4.4 万像素）。
        if style.get("fillColor"):
            gradient = composite_gradient_over_base(gradient, style["fillColor"])
        style["gradient"] = gradient
        if not style.get("fillColor") and gradient["stops"]:
            # Figma/SVG 都要求渐变节点同时有底色（渐变是叠加在填充之上的第一层 paint），
            # 缺底色时半透明停靠点会透出画布白。
            style["fillColor"] = gradient["stops"][0]
    # 元素透明度：整棵子树的合成系数，两端都下发（Figma node.opacity / SVG opacity）。
    op = parse_opacity(opacity)
    if op is not None:
        style["opacity"] = op
    return style
