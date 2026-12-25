# -*- coding: utf-8 -*-
"""v2.0 批处理物化发射端：收集 → 图片/字体上传 → 分片 Plan → 一次性物化。

设计原则：
- 完全复用 `FigmaBridgeAdapter` 的参数构造/校验：这里只替换 `_send` 的传输层，
  绘制逻辑一行不改，保证与 legacy 的像素行为同源。
- `render_design()` 期间 `_send` 不落网，按顺序收集 op；`flush()` 时一次性提交。
- 插件不支持时自动回退 legacy（逐条重放已收集的 op，并做 local id → real id 映射）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Iterable

from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter, FigmaBridgeError

logger = logging.getLogger(__name__)

PLAN_CHUNK_BYTES = 96 * 1024
IMAGE_BATCH_BYTES = 256 * 1024

_CREATE_ACTIONS = {
    "create_frame",
    "create_rectangle",
    "create_ellipse",
    "create_text",
    "create_image",
    "create_vector",
}
_MUTATE_ACTIONS = {"set_rotation", "set_autolayout"}


def normalize_svg_markup(raw: str, width: float, height: float, fill: str = "") -> str:
    """补齐 viewBox/width/height，并把 currentColor 换成实色（零视觉退化）。"""
    svg = str(raw or "").strip()
    if not svg:
        return svg
    width = float(width or 0)
    height = float(height or 0)
    if "viewBox" not in svg and width > 0 and height > 0:
        svg = re.sub(
            r"<svg\b",
            '<svg viewBox="0 0 %s %s"' % (_num(width), _num(height)),
            svg,
            count=1,
            flags=re.IGNORECASE,
        )
    for name, value in (("width", width), ("height", height)):
        if value <= 0:
            continue
        if re.search(r"<svg\b[^>]*\b%s\s*=" % name, svg, re.IGNORECASE):
            continue
        svg = re.sub(
            r"<svg\b",
            '<svg %s="%s"' % (name, _num(value)),
            svg,
            count=1,
            flags=re.IGNORECASE,
        )
    if re.search(r"currentColor", svg, re.IGNORECASE):
        svg = re.sub(r"currentColor", fill or "#000000", svg, flags=re.IGNORECASE)
    return svg


def _num(value: float) -> str:
    return ("%f" % float(value)).rstrip("0").rstrip(".")


def chunk_text(text: str, limit: int = PLAN_CHUNK_BYTES) -> list[str]:
    """按 UTF-8 字节切 JSON 文本，保证不切断多字节字符。"""
    raw = text.encode("utf-8")
    if not raw:
        return [""]
    chunks: list[str] = []
    start = 0
    total = len(raw)
    while start < total:
        end = min(start + limit, total)
        # 若切点落在多字节字符中间，向前退到字符起始字节
        while end > start and end < total and (raw[end] & 0xC0) == 0x80:
            end -= 1
        if end <= start:
            end = min(start + limit, total)
        chunks.append(raw[start:end].decode("utf-8"))
        start = end
    return chunks


def image_batches(assets: dict[str, str], limit: int = IMAGE_BATCH_BYTES) -> Iterable[list[dict[str, str]]]:
    """把 {sha: base64} 按 base64 字符总量切批，避免单帧塞整页图片。"""
    batch: list[dict[str, str]] = []
    size = 0
    for sha, encoded in assets.items():
        item = {"sha256": sha, "imageBase64": encoded}
        need = len(encoded)
        if batch and size + need > limit:
            yield batch
            batch = []
            size = 0
        batch.append(item)
        size += need
    if batch:
        yield batch


def collect_fonts(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 text op（含 richRuns）收集去重后的字体请求。"""
    seen: set[tuple] = set()
    fonts: list[dict[str, Any]] = []

    def add(family, weight, style, strict=False):
        family = str(family or "").strip()
        if not family:
            return
        key = (family.lower(), str(weight or ""), str(style or "").lower())
        if key in seen:
            return
        seen.add(key)
        fonts.append(
            {
                "family": family,
                "weight": weight,
                "style": str(style or ""),
                "strict": bool(strict),
            }
        )

    for op in ops:
        if op.get("op") != "create_text":
            continue
        params = op.get("params") or {}
        add(
            params.get("fontFamily"),
            params.get("fontWeightValue") or params.get("fontWeight"),
            params.get("fontStyle"),
            params.get("fontPolicy") == "strict",
        )
        for run in params.get("richRuns") or []:
            style = (run or {}).get("style") or {}
            add(
                style.get("fontFamily") or params.get("fontFamily"),
                style.get("fontWeight") or params.get("fontWeightValue") or params.get("fontWeight"),
                style.get("fontStyle") or params.get("fontStyle"),
                params.get("fontPolicy") == "strict",
            )
    return fonts


class FigmaBatchAdapter(FigmaBridgeAdapter):
    """把 render_design 的逐节点调用收集成 Plan，一次性物化。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_collection_state()

    def _init_collection_state(self) -> None:
        """纯内存收集状态（v3.1.0 抽出，供离线 FigmaPlanAdapter 零 WS/零配置复用）。"""
        self._collecting = True
        self._ops: list[dict[str, Any]] = []
        self._assets: dict[str, str] = {}
        self._seq = 0
        self._id_map: dict[str, str] = {}
        self.batch_metrics: dict[str, Any] = {}
        self.batch_calls: list[dict[str, Any]] = []

    # ── 收集期 ────────────────────────────────────────────────────────────
    def connect(self) -> None:
        if self._collecting:
            return
        super().connect()

    def _send(self, action: str, params: dict[str, Any], *, request_id: str | None = None) -> Any:
        if not self._collecting:
            return super()._send(action, params, request_id=request_id)
        if action in _CREATE_ACTIONS:
            self._seq += 1
            local_id = "L%d" % self._seq
            payload = dict(params or {})
            if action == "create_image":
                encoded = str(payload.pop("imageBase64", "") or "")
                if encoded:
                    sha = hashlib.sha256(base64.b64decode(encoded)).hexdigest()
                    self._assets.setdefault(sha, encoded)
                    payload["imageHashRef"] = sha
            if action == "create_vector":
                payload["vectorSvg"] = normalize_svg_markup(
                    payload.get("vectorSvg", ""),
                    payload.get("width", 0),
                    payload.get("height", 0),
                    payload.get("fillColor", ""),
                )
            self._ops.append({"id": local_id, "op": action, "params": payload})
            return local_id
        if action in _MUTATE_ACTIONS:
            self._ops.append({"id": "", "op": action, "params": dict(params or {})})
            return {}
        raise RuntimeError(
            "batch emitter 收集期收到未支持命令 %s（请切回 legacy）" % action
        )

    # ── 提交期 ────────────────────────────────────────────────────────────
    def _batch_send(self, action: str, params: dict[str, Any]) -> Any:
        import time

        started = time.perf_counter()
        try:
            return super()._send(action, params)
        finally:
            self.batch_calls.append(
                {
                    "action": action,
                    "seconds": round(time.perf_counter() - started, 4),
                    "bytes": len(json.dumps(params or {}, ensure_ascii=False).encode("utf-8")),
                }
            )

    def flush(self) -> None:
        if not self._collecting:
            return super().flush()
        self._collecting = False
        try:
            self._commit()
        finally:
            self.disconnect()

    def _commit(self) -> None:
        if not self._ops:
            return
        try:
            self._emit_plan()
        except FigmaBridgeError as exc:
            if not self._retryable_disconnect(exc):
                raise
            logger.warning(
                "批处理发射遇断连（%s/%s），等待插件重连后重试一次（不重跑 LLM）",
                exc.code,
                exc.outcome,
            )
            if not self._wait_for_plugin():
                raise
            self._emit_plan(retry=True)

    #: 只有"明确没写进去"的断连才值得重试：`unknown` 可能已经物化了一半，
    #: 重发会得到两套节点。`unknown` 按约定走 abort_plan，不在这里兜。
    DISCONNECT_CODES = ("PLUGIN_DISCONNECTED", "BRIDGE_DISCONNECTED")

    def _retryable_disconnect(self, exc: BaseException) -> bool:
        if not isinstance(exc, FigmaBridgeError):
            return False
        return (
            str(exc.code or "") in self.DISCONNECT_CODES
            and str(exc.outcome or "") == "not-applied"
        )

    def _wait_for_plugin(self, polls: int = 20, interval: float = 0.5) -> bool:
        """轮询 `bridge_capabilities` 直到插件重新握手（最多 10s）。"""
        import time

        for _ in range(max(1, int(polls))):
            time.sleep(interval)
            try:
                self.connect()
                caps = super()._send("bridge_capabilities", {}) or {}
            except Exception:  # noqa: BLE001 - 插件还没回来是常态
                continue
            if "materialize_plan" in set(caps.get("capabilities") or []):
                logger.info("插件已重连（build=%s），重试批处理发射", caps.get("bridgeBuild"))
                return True
        logger.warning("等待插件重连超时，放弃本次批处理发射")
        return False

    def _emit_plan(self, *, retry: bool = False) -> None:
        super().connect()
        try:
            caps = self._batch_send("bridge_capabilities", {}) or {}
            capabilities = set(caps.get("capabilities") or [])
            if "materialize_plan" not in capabilities:
                logger.warning(
                    "插件不支持 materialize_plan（build=%s），batch 自动回退 legacy",
                    caps.get("bridgeBuild"),
                )
                self._legacy_emit()
                self._finalize_semantics()
                return
            self._upload_images()
            font_report = self._preload_fonts()
            run_id = "plan-%s" % hashlib.sha1(
                json.dumps(self._ops, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:16]
            if retry:
                # 重试必须换 runId：上一次可能在插件侧留了半个 plan 的缓冲。
                run_id += "-r1"
            plan_json = json.dumps({"ops": self._ops}, ensure_ascii=False)
            chunks = chunk_text(plan_json)
            for index, data in enumerate(chunks):
                self._batch_send(
                    "plan_chunk",
                    {
                        "runId": run_id,
                        "chunkIndex": index,
                        "totalChunks": len(chunks),
                        "data": data,
                    },
                )
            result = self._batch_send("materialize_plan", {"runId": run_id}) or {}
            self._apply_materialize_result(result)
            self.batch_metrics.update(
                {
                    "mode": "batch",
                    "runId": run_id,
                    "chunks": len(chunks),
                    "maxChunkBytes": max(len(c.encode("utf-8")) for c in chunks),
                    "imageAssets": len(self._assets),
                    "fonts": font_report,
                    "batchCalls": len(self.batch_calls),
                    "batchSeconds": round(
                        sum(item["seconds"] for item in self.batch_calls), 3
                    ),
                    **{
                        key: result.get(key)
                        for key in (
                            "nodeCount",
                            "typeCounts",
                            "emptyTextCount",
                            "zeroWidthNonEmptyTextCount",
                            "zeroWidthTextCount",
                            "silentInterFallbackCount",
                            "elapsedMs",
                        )
                    },
                }
            )
            self._finalize_semantics()
        except Exception:
            raise

    def _apply_materialize_result(self, result: dict[str, Any]) -> None:
        root_id = str(result.get("rootId") or "")
        if root_id:
            self._root_frame_id = root_id
        self._id_map = {
            str(key): str(value)
            for key, value in (result.get("idMap") or {}).items()
        }

    def _upload_images(self) -> None:
        for batch in image_batches(self._assets):
            self._batch_send("upload_image_assets", {"assets": batch})

    def _preload_fonts(self) -> dict[str, Any]:
        fonts = collect_fonts(self._ops)
        if not fonts:
            return {"loadedCount": 0, "cachedCount": 0, "fallbacks": [], "elapsedMs": 0}
        return self._batch_send("preload_fonts", {"fonts": fonts}) or {}

    def _finalize_semantics(self) -> None:
        # 把收集期记录的 local id 换成真实 id，再走原有语义组件化（视觉不变）
        for group in self._semantic_rendered.values():
            for member in group.get("members", {}).values():
                node_id = str(member.get("nodeId") or "")
                if node_id in self._id_map:
                    member["nodeId"] = self._id_map[node_id]
        super().finalize_semantic_componentization()

    # ── 旧插件回退 ────────────────────────────────────────────────────────
    def _legacy_emit(self) -> None:
        id_map: dict[str, str] = {}
        root_id = None
        for op in self._ops:
            action = str(op.get("op") or "")
            params = dict(op.get("params") or {})
            if params.get("parentId"):
                params["parentId"] = id_map.get(params["parentId"], params["parentId"])
            if params.get("nodeId"):
                params["nodeId"] = id_map.get(params["nodeId"], params["nodeId"])
            if action == "create_image" and op["params"].get("imageHashRef"):
                sha = str(op["params"]["imageHashRef"])
                encoded = self._assets.get(sha)
                if encoded:
                    params["imageBase64"] = encoded
                params.pop("imageHashRef", None)
            result = super()._send(action, params)
            local_id = str(op.get("id") or "")
            if local_id and result:
                id_map[local_id] = str(result)
                if action == "create_frame" and not root_id:
                    root_id = str(result)
        self._id_map = id_map
        if root_id:
            self._root_frame_id = root_id
        self.batch_metrics.update(
            {
                "mode": "legacy-fallback",
                "ops": len(self._ops),
                "imageAssets": len(self._assets),
            }
        )
