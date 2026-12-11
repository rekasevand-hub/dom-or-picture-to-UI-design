"""Resolve generic CSS font requests to Chromium platform-font evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable


FONT_PROBE_ATTRIBUTE = "data-p1-font-probe-id"
GENERIC_FONT_FAMILIES = {
    "serif",
    "sans-serif",
    "monospace",
    "cursive",
    "fantasy",
    "system-ui",
    "ui-serif",
    "ui-sans-serif",
    "ui-monospace",
}
FONT_PROBE_CLEANUP_JS = r"""
(prefix) => {
  let removed = 0;
  const roots = [document];
  while (roots.length) {
    const root = roots.pop();
    for (const el of root.querySelectorAll('*')) {
      const value = el.getAttribute('data-p1-font-probe-id') || '';
      if (value.startsWith(prefix)) {
        el.removeAttribute('data-p1-font-probe-id');
        removed += 1;
      }
      if (el.shadowRoot) roots.push(el.shadowRoot);
    }
  }
  return removed;
}
"""


@dataclass(frozen=True, slots=True)
class FontFaceIdentity:
    declared_family: str
    resolved_family: str
    actual_family: str | None
    resolution: str

    @property
    def gate_status(self) -> str:
        if self.resolution in {
            "font-evidence-missing",
            "ambiguous-platform-font",
        } or not self.actual_family:
            return "blocked-font/partial"
        if self.resolution == "browser-platform-font":
            return "pass"
        if not _family_matches(self.resolved_family, self.actual_family):
            return "blocked-font/fail"
        return "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "declared_family": self.declared_family,
            "resolved_family": self.resolved_family,
            "actual_family": self.actual_family,
            "resolution": self.resolution,
            "gate_status": self.gate_status,
        }


def evaluate_font_face(
    *,
    declared_family: Any,
    resolved_family: Any,
    actual_family: Any,
    resolution: Any,
) -> FontFaceIdentity:
    """Keep declared, resolved and actual faces separate for hard-gate reporting."""
    return FontFaceIdentity(
        declared_family=str(declared_family or "").strip(),
        resolved_family=str(resolved_family or "").strip(),
        actual_family=str(actual_family or "").strip() or None,
        resolution=str(resolution or "font-evidence-missing").strip(),
    )


def _family_matches(candidates: str, actual: str) -> bool:
    normalized_actual = str(actual or "").strip().strip("\"'").casefold()
    if not normalized_actual:
        return False
    values = [
        item.strip().strip("\"'").casefold()
        for item in re.split(r"\s*,\s*", str(candidates or ""))
        if item.strip()
    ]
    return normalized_actual in values


class PlatformFontProbe:
    """Own one Chromium CDP session and resolve marked generic-font elements."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.cdp = page.context.new_cdp_session(page)
        self.cdp.send("DOM.enable")
        self.cdp.send("CSS.enable")
        self.cdp.send(
            "DOM.getDocument",
            {"depth": -1, "pierce": True},
        )

    def __call__(
        self,
        frame: Any,
        prefix: str,
        nodes: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        node_list = list(nodes)
        errors = []
        try:
            self.cdp.send(
                "DOM.getDocument",
                {"depth": -1, "pierce": True},
            )
            rows = collect_platform_font_rows(self.cdp, node_list)
        except Exception as exc:  # noqa: BLE001 - preserve DOM capture
            rows = {}
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            try:
                frame.evaluate(FONT_PROBE_CLEANUP_JS, prefix)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass
        summary = apply_platform_font_provenance(node_list, rows)
        # 先按 CDP 证据落字族，再对整批含 CJK 的节点做可渲染字族兜底：
        # 没有 probe 证据的节点 `fontFamily` 还是整条 CSS 栈，Figma 认不出来。
        summary.update(ensure_cjk_font_family(node_list))
        summary["errors"] = errors
        summary["status"] = (
            "pass"
            if not errors
            and summary["missing_count"] == 0
            and summary["ambiguous_count"] == 0
            else "partial"
        )
        return summary


#: CJK 文本判定：汉字（含扩展 A / 兼容区）、假名、谚文。只要命中一个字就算 CJK 节点。
_CJK_RE = re.compile(
    "[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\u3040-\u30ff\uac00-\ud7af]"
)
#: 支持中日韩字形的字体族关键字（小写匹配，去引号与空格后比较）。
_CJK_FONT_HINTS = (
    "notosanssc",
    "notosanscjk",
    "notoserifcjk",
    "sourcehansans",
    "sourcehanserif",
    "pingfangsc",
    "pingfang",
    "microsoftyahei",
    "微软雅黑",
    "hiraginosansgb",
    "hiragino",
    "simhei",
    "simsun",
    "songti",
    "heiti",
    "dengxian",
    "等线",
    "苹方",
    "黑体",
    "宋体",
    "思源黑体",
    "思源宋体",
)
#: 请求栈里一个 CJK 字体都没有时的兜底。Figma 云端原生带这个字族。
CJK_FALLBACK_FAMILY = "Noto Sans SC"


def has_cjk_text(value: Any) -> bool:
    """文本里有没有中日韩字符。空白与纯拉丁/符号一律返回 False。"""
    return bool(_CJK_RE.search(str(value or "")))


def _family_tokens(stack: Any) -> list[str]:
    """把 CSS `font-family` 栈切成字体族名（去引号，保留原始大小写）。"""
    tokens = []
    for raw in re.split(r"\s*,\s*", str(stack or "")):
        name = raw.strip().strip("\"'").strip()
        if name:
            tokens.append(name)
    return tokens


def is_cjk_capable_family(name: Any) -> bool:
    """这个字体族名是否属于"带中日韩字形"的那一类。"""
    key = re.sub(r"[\s\-\_]+", "", str(name or "").lower())
    return any(hint in key for hint in _CJK_FONT_HINTS)


#: 页面私有 `@font-face` 常用的后缀：`Noto Sans SC Local` / `... Web` / `... Subset`。
#: 这些名字**只存在于页面里**，Figma 端没有同名家族 → 整页中文回退 Inter 全空白
#: （实测 124/143 个文本节点 silentInterFallback）。
_PRIVATE_FAMILY_SUFFIX = re.compile(
    r"[\s\-_]+(?:local|web|webfont|subset|variable|vf|regular|cyrillic)$", re.IGNORECASE
)

#: Figma 端确实存在的 CJK 家族（规范化到小写后比较）。命中白名单才敢直接把名字
#: 交给 Figma；只"名字里带 noto sans sc"是不够的（`Noto Sans SC Local` 就带）。
KNOWN_CJK_FAMILIES = frozenset(
    {
        "noto sans sc",
        "noto serif sc",
        "noto sans cjk sc",
        "noto serif cjk sc",
        "source han sans sc",
        "source han serif sc",
        "pingfang sc",
        "microsoft yahei",
        "microsoft jhenghei",
        "hiragino sans gb",
        "simhei",
        "simsun",
        "songti sc",
        "heiti sc",
        "dengxian",
        "arial unicode ms",
    }
)


def canonical_font_family(name: Any) -> str:
    """剥掉页面私有后缀，得到 Figma 端可能存在的家族名。

    `Noto Sans SC Local` → `Noto Sans SC`；`Source Han Sans SC Web` → `Source Han Sans SC`。
    顺带复用 `normalize_font_face_family` 去掉字重词（`... Thin` → `...`）。
    """
    text = re.sub(r"\s+", " ", str(name or "").strip().strip("\"'")).strip()
    while True:
        stripped = _PRIVATE_FAMILY_SUFFIX.sub("", text).strip()
        if stripped == text or not stripped:
            break
        text = stripped
    return normalize_font_face_family(text)


def is_known_cjk_family(name: Any) -> bool:
    """规范化后的家族名是否在 Figma 可用的 CJK 家族白名单里。"""
    return canonical_font_family(name).lower() in KNOWN_CJK_FAMILIES


def resolve_cjk_font_family(requested: Any, text: Any) -> str | None:
    """含 CJK 文本时，从请求栈里挑出**首个支持 CJK 的字体族**。

    返回 `None` 表示"不需要改写"（纯拉丁文本，调用方保持原行为）。
    请求栈全是纯拉丁字体（例如只有 `Arial`）时回退 `CJK_FALLBACK_FAMILY`
    —— 否则 Figma 会按首个拉丁字族渲染，中日韩字符全成空洞。
    """
    if not has_cjk_text(text):
        return None
    tokens = _family_tokens(requested)
    # 第一轮：只认**Figma 端确实存在**的家族（先剥 `Local / Web / Subset` 私有后缀）。
    # `Noto Sans SC Local` 剥完就是 `Noto Sans SC`；不剥会把不存在的家族名交给 Figma，
    # 整页中文回退 Inter 变空白。
    for family in tokens:
        canonical = canonical_font_family(family)
        if canonical and is_known_cjk_family(canonical):
            return canonical
    # 第二轮：白名单没命中，但对"确实带 CJK 字形"的家族仍按规范化名字放行
    # （冷门但真装了的字族），至少比回退拉丁字族多一次机会。
    for family in tokens:
        canonical = canonical_font_family(family)
        if canonical and is_cjk_capable_family(canonical):
            return canonical
    return CJK_FALLBACK_FAMILY


def ensure_cjk_font_family(nodes: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """对**所有**含 CJK 的节点补齐可渲染字族（不改纯拉丁节点的任何值）。

    `apply_platform_font_provenance` 只在 CDP 有证据时才落 `fontFamily`，而真实站点里
    大量节点拿不到 probe 结果、`fontFamily` 仍是整条 CSS 栈。Figma 只认单个字族名，
    整条栈送进去等于没指定，最终按首个拉丁字族回退 → 中文留空洞。
    """
    inspected = 0
    changed = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        text = node.get("text") or node.get("placeholder") or node.get("value")
        if not has_cjk_text(text):
            continue
        inspected += 1
        # **必须优先看请求栈**：`fontFamily` 这时候可能已经被 `platformFonts`
        # 覆盖成具体字面名（`Noto Sans SC Thin`），它含 `notosanssc` 关键字会被
        # 判成"支持 CJK"，于是这条归一化规则空转（v2.5 的 4 处缺字就是这么来的）。
        requested = node.get("fontFamilyRequested") or node.get("fontFamily")
        resolved = resolve_cjk_font_family(requested, text)
        if not resolved:
            continue
        if str(node.get("fontFamily") or "") != resolved:
            node.setdefault("fontFamilyRequested", requested)
            node["fontFamily"] = resolved
            node["fontFamilyResolution"] = "cjk-stack-preference"
            changed += 1
    return {"cjk_node_count": inspected, "cjk_resolved_count": changed}


#: 字面名尾部常见的字重/字形词：`Noto Sans SC Thin` 是"字面"不是"家族"。
_FACE_WEIGHT_WORDS = {
    "thin", "extralight", "ultralight", "light", "regular", "book", "medium",
    "semibold", "demibold", "bold", "extrabold", "ultrabold", "black", "heavy",
    "italic", "oblique",
}


def normalize_font_face_family(name: Any) -> str:
    """把 `platformFonts` 报的具体字面名归一化回家族名。

    CDP 的 `familyName` 会给出 `Noto Sans SC Thin` / `... Light` / `... Bold` 这种
    带字重后缀的**字面名**（`isCustomFont: true`）。Figma 只有家族 `Noto Sans SC`，
    直接拿字面名去建文本节点会整段缺字（真机实测 4 处中文空洞，glyphCount 恰好
    等于缺字数）。这里按尾部字重词反复剥离，直到剩下家族名。
    """
    tokens = str(name or "").strip().split()
    while len(tokens) > 1 and re.sub(r"[^a-z]", "", tokens[-1].lower()) in _FACE_WEIGHT_WORDS:
        tokens.pop()
    return " ".join(tokens)


def is_generic_font_stack(value: Any) -> bool:
    families = [
        item.strip().strip("\"'").strip().lower()
        for item in re.split(r"\s*,\s*", str(value or ""))
        if item.strip()
    ]
    return bool(families) and all(
        family in GENERIC_FONT_FAMILIES for family in families
    )


def collect_platform_font_rows(
    cdp: Any,
    nodes: Iterable[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Read exact Chromium platform fonts for nodes carrying probe markers."""
    rows_by_probe_id: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        probe_id = str(node.get("fontProbeId") or "")
        if not probe_id:
            continue
        search = cdp.send(
            "DOM.performSearch",
            {
                "query": probe_id,
                "includeUserAgentShadowDOM": False,
            },
        )
        search_id = str((search or {}).get("searchId") or "")
        if not search_id:
            continue
        try:
            result_count = int((search or {}).get("resultCount") or 0)
            if result_count <= 0:
                continue
            results = cdp.send(
                "DOM.getSearchResults",
                {
                    "searchId": search_id,
                    "fromIndex": 0,
                    "toIndex": result_count,
                },
            )
            for node_id in (results or {}).get("nodeIds") or []:
                described = cdp.send(
                    "DOM.describeNode",
                    {"nodeId": node_id, "depth": 0, "pierce": True},
                )
                description = (described or {}).get("node") or {}
                attributes = description.get("attributes") or []
                attrs = dict(zip(attributes[0::2], attributes[1::2]))
                if attrs.get(FONT_PROBE_ATTRIBUTE) != probe_id:
                    continue
                report = cdp.send(
                    "CSS.getPlatformFontsForNode",
                    {"nodeId": node_id},
                )
                fonts = [
                    {
                        "familyName": str(item.get("familyName") or ""),
                        "postScriptName": item.get("postScriptName"),
                        "isCustomFont": bool(item.get("isCustomFont")),
                        "glyphCount": int(item.get("glyphCount") or 0),
                    }
                    for item in (report or {}).get("fonts") or []
                    if isinstance(item, dict)
                    and str(item.get("familyName") or "").strip()
                ]
                if fonts:
                    rows_by_probe_id[probe_id] = fonts
                    break
        finally:
            try:
                cdp.send(
                    "DOM.discardSearchResults",
                    {"searchId": search_id},
                )
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass
    return rows_by_probe_id


def apply_platform_font_provenance(
    nodes: Iterable[dict[str, Any]],
    rows_by_probe_id: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Apply CDP platform-font rows without inventing a face for mixed runs."""
    counts = {
        "generic_node_count": 0,
        "resolved_count": 0,
        "ambiguous_count": 0,
        "missing_count": 0,
    }
    for node in nodes:
        if not isinstance(node, dict):
            continue
        probe_id = node.pop("fontProbeId", None)
        if not probe_id:
            continue
        counts["generic_node_count"] += 1
        requested = str(node.get("fontFamily") or "").strip()
        rows = [
            dict(row)
            for row in (rows_by_probe_id.get(str(probe_id)) or [])
            if isinstance(row, dict) and str(row.get("familyName") or "").strip()
        ]
        if not rows:
            node["fontFamilyResolution"] = "font-evidence-missing"
            counts["missing_count"] += 1
            continue
        node["platformFonts"] = rows
        families = {
            str(row["familyName"]).strip()
            for row in rows
            if str(row.get("familyName") or "").strip()
        }
        if len(families) == 1:
            resolved = normalize_font_face_family(next(iter(families)))
            node["fontFamilyRequested"] = requested
            node["fontFamily"] = resolved
            node["fontFamilyResolution"] = "browser-platform-font"
            counts["resolved_count"] += 1
        else:
            node["fontFamilyResolution"] = "ambiguous-platform-font"
            counts["ambiguous_count"] += 1
    return counts
