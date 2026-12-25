"""用户轻量反馈（赞 / 踩）：输入校验、sha256 解析、feedback.jsonl 双写。

`feedback.jsonl` 每一行严格兼容 `src/tuning/feedback.py::read_feedback()` 的读取协议：
必需字段 `sha256 / verdict / tags / note / profile_id / ts`，并附带工作台上下文扩展字段
`job_id / route / tool / tier / preset / submitted_by`。
同一任务多次评价会追加新行（`read_feedback` 同 sha 取最后一条），SQLite 侧按键覆盖更新。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import redact_for_output
from .schemas import WorkbenchInputError

FEEDBACK_VERDICTS = ("up", "down")
FEEDBACK_TAGS = ("布局错位", "文字/字体异常", "图标/图片缺失", "图层难编辑", "样式偏差")
MAX_FEEDBACK_NOTE = 500
MAX_FEEDBACK_TAGS = 8
DEFAULT_PROFILE_ID = "default"

_JSONL_LOCK = threading.Lock()


def normalize_feedback_payload(raw: Any) -> dict[str, Any]:
    """校验并规范化 POST /api/jobs/{id}/feedback 请求体。"""
    if not isinstance(raw, dict):
        raise WorkbenchInputError("反馈请求体必须是 JSON 对象")
    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in FEEDBACK_VERDICTS:
        raise WorkbenchInputError("verdict 只支持 up 或 down")

    tags_raw = raw.get("tags")
    tags: list[str] = []
    if tags_raw is not None:
        if isinstance(tags_raw, str) or not isinstance(tags_raw, (list, tuple)):
            raise WorkbenchInputError("tags 必须是字符串数组")
        if len(tags_raw) > MAX_FEEDBACK_TAGS:
            raise WorkbenchInputError(f"tags 最多 {MAX_FEEDBACK_TAGS} 个")
        seen: set[str] = set()
        for item in tags_raw:
            if not isinstance(item, str):
                raise WorkbenchInputError("tags 必须是字符串数组")
            tag = item.strip()
            if not tag:
                continue
            if tag not in FEEDBACK_TAGS:
                raise WorkbenchInputError(
                    f"不支持的 tags: {tag}（可选: {' / '.join(FEEDBACK_TAGS)}）"
                )
            if tag not in seen:
                seen.add(tag)
                tags.append(tag)

    note_raw = raw.get("note")
    if note_raw is None:
        note = ""
    elif isinstance(note_raw, str):
        note = note_raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    else:
        raise WorkbenchInputError("note 必须是字符串")
    if len(note) > MAX_FEEDBACK_NOTE:
        raise WorkbenchInputError(f"note 最多 {MAX_FEEDBACK_NOTE} 字")
    if note:
        note = redact_for_output(note)
        if len(note) > MAX_FEEDBACK_NOTE:
            note = note[:MAX_FEEDBACK_NOTE]

    return {"verdict": verdict, "tags": tags, "note": note}


def normalize_url_for_feedback(value: Any) -> str:
    """规范化网页 URL：协议/主机小写、去默认端口、补根路径、去 fragment。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return text
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _request_dict(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("request_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def resolve_feedback_sha256(job: dict[str, Any], db: Any | None = None) -> str:
    """优先输入截图真实文件 sha256；网页任务回退为规范化 URL 的 sha256。"""
    request = _request_dict(job)
    candidates: list[str] = []
    if job.get("upload_path"):
        candidates.append(str(job["upload_path"]))
    if request.get("image_path"):
        candidates.append(str(request["image_path"]))
    parent_id = job.get("reuse_of") or job.get("parent_job_id")
    if db is not None and parent_id:
        try:
            parent = db.get_job(str(parent_id))
        except Exception:
            parent = None
        if parent:
            parent_req = _request_dict(parent)
            if parent.get("upload_path"):
                candidates.append(str(parent["upload_path"]))
            if parent_req.get("image_path"):
                candidates.append(str(parent_req["image_path"]))
            if not request.get("url") and parent_req.get("url"):
                request = {**request, "url": parent_req.get("url")}
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        digest = _file_sha256(Path(candidate))
        if digest:
            return digest
    url = request.get("url")
    if url:
        normalized = normalize_url_for_feedback(url)
        if normalized:
            return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    fallback = f"job:{job.get('id') or ''}"
    return hashlib.sha256(fallback.encode("utf-8")).hexdigest()


def build_feedback_record(
    *,
    job: dict[str, Any],
    feedback: dict[str, Any],
    sha256: str,
    ts: float | None = None,
) -> dict[str, Any]:
    """构造单行 JSONL：核心字段对齐 src/tuning/feedback.py，附带工作台上下文。"""
    moment = datetime.fromtimestamp(float(ts if ts is not None else time.time())).astimezone()
    return {
        "sha256": str(sha256).strip().lower(),
        "verdict": str(feedback.get("verdict") or ""),
        "tags": [str(tag) for tag in (feedback.get("tags") or [])],
        "note": str(feedback.get("note") or ""),
        "profile_id": DEFAULT_PROFILE_ID,
        "ts": moment.isoformat(timespec="seconds"),
        "job_id": str(job.get("id") or ""),
        "route": str(job.get("route") or ""),
        "tool": str(job.get("tool") or ""),
        "tier": job.get("tier"),
        "preset": job.get("preset"),
        "submitted_by": str(job.get("submitted_by") or "anonymous"),
    }


def append_feedback_jsonl(path: str | Path, record: dict[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    with _JSONL_LOCK:
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
    return target


__all__ = [
    "DEFAULT_PROFILE_ID",
    "FEEDBACK_TAGS",
    "FEEDBACK_VERDICTS",
    "MAX_FEEDBACK_NOTE",
    "MAX_FEEDBACK_TAGS",
    "append_feedback_jsonl",
    "build_feedback_record",
    "normalize_feedback_payload",
    "normalize_url_for_feedback",
    "resolve_feedback_sha256",
]
