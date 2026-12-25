"""产物发现、安全路径解析、报告摘要与 bundle.zip 打包。"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

#: 关键产物角色：按优先级尝试的候选相对路径
ARTIFACT_ROLES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("final_html", ("final.html",), True),
    (
        "design_json",
        ("12_design.json", "run_figma/12_design.json", "ax1/12_design.json", "ax2/12_design.json"),
        True,
    ),
    ("prototype_rp", ("prototype.rp", "ax1/prototype.rp", "ax2/prototype.rp"), True),
    (
        "screenshot",
        ("00_screenshot.png", "ax1/00_screenshot.png", "run_figma/00_screenshot.png"),
        True,
    ),
    (
        "figma_export",
        ("run_figma/figma/export.png", "figma/export.png", "run_figma/figma_render.png"),
        True,
    ),
    ("figma_plan", ("figma_plan.json", "run_figma/figma_plan.json"), False),
    ("hybrid_report", ("hybrid_report.json",), True),
    ("manifest", ("manifest.json",), False),
    ("grounding_pack", ("grounding_pack.json",), False),
    ("axure_evidence", ("axure_evidence.json", "ax1/axure_evidence.json"), False),
    ("prototype_svg", ("prototype.svg", "run_figma/prototype.svg"), False),
    ("render_png", ("render.png",), False),
)

#: bundle.zip 里固定的归档名 -> 候选相对路径
BUNDLE_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("final.html", ("final.html",)),
    (
        "12_design.json",
        ("12_design.json", "run_figma/12_design.json", "ax1/12_design.json"),
    ),
    ("prototype.rp", ("prototype.rp", "ax1/prototype.rp")),
    ("00_screenshot.png", ("00_screenshot.png", "ax1/00_screenshot.png")),
    (
        "figma_export.png",
        ("run_figma/figma/export.png", "figma/export.png", "run_figma/figma_render.png"),
    ),
    ("figma_plan.json", ("figma_plan.json", "run_figma/figma_plan.json")),
    ("hybrid_report.json", ("hybrid_report.json",)),
    ("manifest.json", ("manifest.json",)),
    ("prototype.svg", ("prototype.svg", "run_figma/prototype.svg")),
)

#: 列表时跳过的高速中间产物目录（仍可通过精确路径取，只是不铺满列表）
_SKIP_DIRS = {"icons", "escapes", "capture_attempts", "assets", "__pycache__"}


class ArtifactError(Exception):
    def __init__(self, message: str, status_code: int = 404) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


def job_out_dir(job_dir: str | Path) -> Path:
    return Path(job_dir) / "out"


def kind_for_path(rel_path: str) -> str:
    suffix = PurePosixPath(rel_path).suffix.lower()
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix == ".svg":
        return "svg"
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        return "image"
    if suffix == ".json":
        return "json"
    if suffix == ".rp":
        return "axure"
    if suffix == ".zip":
        return "archive"
    if suffix in {".txt", ".log", ".md"}:
        return "text"
    return "binary"


def media_type_for_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".html", ".htm"}:
        return "text/html; charset=utf-8"
    if suffix == ".json":
        return "application/json; charset=utf-8"
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".rp":
        return "application/octet-stream"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _artifact_url(job_id: str | None, rel: str) -> str:
    encoded = quote(rel, safe="/")
    prefix = f"/api/jobs/{job_id}" if job_id else "/api/jobs/{job_id}"
    return f"{prefix}/artifacts/{encoded}"


def role_paths_present(out_dir: str | Path) -> dict[str, str]:
    """返回当前已存在的关键角色 -> 相对路径（posix）。"""
    root = Path(out_dir)
    present: dict[str, str] = {}
    if not root.is_dir():
        return present
    for role, candidates, _primary in ARTIFACT_ROLES:
        for rel in candidates:
            if (root / rel).is_file():
                present[role] = rel
                break
    return present


def _artifact_entry(
    job_id: str | None,
    rel: str,
    path: Path,
    *,
    role: str | None = None,
    primary: bool = False,
) -> dict[str, Any]:
    try:
        stat = path.stat()
        size = int(stat.st_size)
        mtime = float(stat.st_mtime)
    except OSError:
        size = 0
        mtime = 0.0
    return {
        "name": PurePosixPath(rel).name,
        "path": rel,
        "role": role,
        "kind": kind_for_path(rel),
        "size": size,
        "mtime": mtime,
        "primary": bool(primary),
        "url": _artifact_url(job_id, rel),
    }


def list_artifacts(
    job_dir: str | Path, *, job_id: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    out_dir = job_out_dir(job_dir)
    if not out_dir.is_dir():
        return []
    out_root = out_dir.resolve()
    entries: dict[str, dict[str, Any]] = {}
    role_by_path: dict[str, tuple[str, bool]] = {}
    for role, candidates, primary in ARTIFACT_ROLES:
        for rel in candidates:
            candidate = out_dir / rel
            if candidate.is_file():
                try:
                    if not candidate.resolve().is_relative_to(out_root):
                        continue
                except OSError:
                    continue
                role_by_path[rel] = (role, primary)
                break

    for rel, (role, primary) in role_by_path.items():
        path = out_dir / rel
        entries[rel] = _artifact_entry(
            job_id, rel, path, role=role, primary=primary
        )

    limit = max(1, int(limit))
    if len(entries) < limit:
        for current, dirnames, filenames in os.walk(out_dir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for filename in sorted(filenames):
                rel_path = Path(current, filename).relative_to(out_dir).as_posix()
                if rel_path in entries:
                    continue
                candidate = Path(current, filename)
                try:
                    resolved = candidate.resolve()
                    if not resolved.is_relative_to(out_root) or not resolved.is_file():
                        continue
                except OSError:
                    continue
                entries[rel_path] = _artifact_entry(job_id, rel_path, candidate)
                if len(entries) >= limit:
                    break
            if len(entries) >= limit:
                break
    ordered = sorted(
        entries.values(),
        key=lambda e: (0 if e["primary"] else 1, 0 if e["role"] else 1, e["path"]),
    )
    return ordered


def resolve_artifact_path(job_dir: str | Path, artifact_path: str) -> Path:
    """解析并校验产物相对路径（拒绝绝对路径、..、盘符与符号链接逃逸）。"""
    raw = str(artifact_path or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ArtifactError("非法产物路径", 400)
    if len(raw) >= 2 and raw[1] == ":":
        raise ArtifactError("非法产物路径", 400)
    parts = PurePosixPath(raw).parts
    if any(part == ".." for part in parts):
        raise ArtifactError("非法产物路径", 400)
    out_dir = job_out_dir(job_dir)
    try:
        out_root = out_dir.resolve()
    except OSError as exc:
        raise ArtifactError("产物目录不可用", 404) from exc
    if not out_root.is_dir():
        raise ArtifactError("产物尚未生成", 404)
    candidate = (out_dir / raw).resolve()
    try:
        if not candidate.is_relative_to(out_root):
            raise ArtifactError("非法产物路径", 400)
    except ValueError as exc:
        raise ArtifactError("非法产物路径", 400) from exc
    if not candidate.is_file():
        raise ArtifactError("产物不存在", 404)
    return candidate


def collect_bundle_files(job_dir: str | Path) -> list[tuple[str, Path]]:
    out_dir = job_out_dir(job_dir)
    files: list[tuple[str, Path]] = []
    if not out_dir.is_dir():
        return files
    for archive_name, candidates in BUNDLE_CANDIDATES:
        for rel in candidates:
            candidate = out_dir / rel
            if candidate.is_file():
                files.append((archive_name, candidate))
                break
    return files


def build_bundle_zip(job_dir: str | Path) -> bytes:
    files = collect_bundle_files(job_dir)
    if not files:
        raise ArtifactError("暂无可打包产物", 404)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for archive_name, path in files:
            archive.write(path, arcname=archive_name)
    return buffer.getvalue()


def load_report(job_dir: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    out_dir = job_out_dir(job_dir)
    for filename in ("hybrid_report.json", "manifest.json"):
        path = out_dir / filename
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ArtifactError(f"报告文件解析失败: {filename}", 500) from exc
            if isinstance(payload, dict):
                return payload, filename
    return None, None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _design_quality(out_dir: Path) -> tuple[dict[str, Any] | None, dict[str, str]]:
    roles = role_paths_present(out_dir)
    rel = roles.get("design_json")
    if not rel:
        return None, roles
    design = _read_json(out_dir / rel)
    if design is None:
        return None, roles
    try:
        from src.tuning import metrics as quality_metrics

        return quality_metrics.quality_report(design, 0), roles
    except Exception:  # noqa: BLE001 - 指标失败不影响任务汇总
        elements = design.get("elements")
        return (
            {"elements": len(elements) if isinstance(elements, list) else 0},
            roles,
        )


def _axure_summary(out_dir: Path, roles: dict[str, str]) -> dict[str, Any] | None:
    rel = roles.get("axure_evidence")
    if not rel:
        return None
    evidence = _read_json(out_dir / rel)
    if evidence is None:
        return None
    comparison = evidence.get("comparison") or {}
    integrity = evidence.get("integrity") or {}
    self_check = evidence.get("self_check") or {}
    return {
        "widgets": comparison.get("widget_count"),
        "native_controls": comparison.get("primary_widget_count"),
        "content_mismatches": comparison.get("content_mismatches"),
        "comparison_ok": comparison.get("ok"),
        "integrity_ok": integrity.get("ok"),
        "self_check_ok": self_check.get("ok"),
        "page_count": comparison.get("page_count") or integrity.get("pages"),
        "asset_count": comparison.get("asset_count"),
    }


def build_result_summary(
    job: dict[str, Any], out_dir: str | Path, *, exit_code: int | None = None
) -> dict[str, Any]:
    """从 hybrid_report.json / manifest.json / 12_design.json 提取终态摘要。"""
    out_path = Path(out_dir)
    summary: dict[str, Any] = {
        "route": job.get("route"),
        "tool": job.get("tool"),
        "kind": job.get("kind"),
        "exit_code": exit_code if exit_code is not None else job.get("exit_code"),
        "total_seconds": None,
        "duration_seconds": None,
        "cost_usd": None,
        "raw_cost_usd": None,
        "editability": None,
        "text_completeness": None,
        "elements": None,
        "gate_passed": None,
        "winner_label": None,
        "figma_vs_ref": None,
        "figma_vs_browser": None,
        "figma_plan": None,
        "axure_widgets": None,
        "axure": None,
    }
    report = _read_json(out_path / "hybrid_report.json")
    if report is not None:
        composition = report.get("composition") or {}
        emit = report.get("emit") or {}
        cost = report.get("cost") or {}
        quality = emit.get("quality") or {}
        axure = emit.get("axure") or {}
        pack_meta = report.get("pack") or {}
        tier_info = report.get("tier") if isinstance(report.get("tier"), dict) else {}
        summary.update(
            {
                "report_type": "hybrid",
                "total_seconds": report.get("total_seconds"),
                "duration_seconds": report.get("total_seconds"),
                "cost_usd": cost.get("discounted_usd"),
                "raw_cost_usd": cost.get("raw_usd"),
                "cost_calls": cost.get("calls"),
                "editability": quality.get("editability"),
                "text_completeness": quality.get("text_completeness"),
                "elements": quality.get("elements"),
                "gate_passed": composition.get("gate_passed"),
                "structure_degraded": composition.get("structure_degraded"),
                "winner_label": composition.get("winner_label"),
                "winner_round": composition.get("winner_round"),
                "figma_vs_ref": emit.get("figma_vs_ref"),
                "figma_vs_browser": emit.get("figma_vs_browser"),
                "tokens": report.get("tokens"),
                "tier": report.get("tier_name") or tier_info.get("tier"),
                "tier_degraded": report.get("tier_degraded"),
                "perception_seconds": pack_meta.get("perception_seconds"),
                "text_count": pack_meta.get("text_count"),
            }
        )
        if axure:
            summary["axure_widgets"] = axure.get("widgets")
            summary["axure"] = {
                "widgets": axure.get("widgets"),
                "identical": axure.get("identical"),
                "sha256": axure.get("sha256"),
                "size": axure.get("size"),
                "content_mismatches": axure.get("content_mismatches"),
                "native_controls": axure.get("native_controls"),
            }
    else:
        manifest = _read_json(out_path / "manifest.json")
        if manifest is not None:
            summary.update(
                {
                    "report_type": "manifest",
                    "total_seconds": manifest.get("seconds"),
                    "duration_seconds": manifest.get("seconds"),
                    "cost_usd": 0.0,
                    "raw_cost_usd": 0.0,
                    "route": manifest.get("route") or job.get("route"),
                    "requested_route": manifest.get("requested_route"),
                    "effective_route": manifest.get("route"),
                    "title": manifest.get("title"),
                    "input_kind": manifest.get("input_kind"),
                }
            )
        quality, _roles = _design_quality(out_path)
        if quality is not None:
            summary["editability"] = quality.get("editability")
            summary["text_completeness"] = quality.get("text_completeness")
            summary["elements"] = quality.get("elements")
            summary["quality"] = quality
        axure = _axure_summary(out_path, role_paths_present(out_path))
        if axure is not None:
            summary["axure"] = axure
            summary["axure_widgets"] = axure.get("widgets")

    roles = role_paths_present(out_path)
    plan_summary = _figma_plan_summary(out_path, roles)
    if plan_summary is not None:
        summary["figma_plan"] = plan_summary
    summary["artifacts"] = [
        {"role": role, "path": rel} for role, rel in sorted(roles.items())
    ]
    return summary


def _figma_plan_summary(
    out_dir: Path, roles: dict[str, str]
) -> dict[str, Any] | None:
    """无头 Figma 计划包轻量统计（只读根 stats，避免把 1~2MB ops 整份塞进摘要）。"""
    rel = roles.get("figma_plan")
    if not rel:
        return None
    path = out_dir / rel
    try:
        size_bytes = int(path.stat().st_size)
    except OSError:
        size_bytes = None
    payload = _read_json(path)
    if payload is None:
        return {"path": rel, "size_bytes": size_bytes}
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    ops = stats.get("ops")
    if ops is None:
        ops = len(payload.get("ops") or [])
    images = stats.get("images")
    if images is None:
        images = len(payload.get("assets") or {})
    fonts = stats.get("fonts")
    if fonts is None:
        fonts = len(payload.get("fonts") or [])
    return {
        "path": rel,
        "size_bytes": size_bytes,
        "schema": payload.get("schema"),
        "bridge_build": payload.get("bridge_build"),
        "design_name": payload.get("design_name"),
        "ops": int(ops or 0),
        "images": int(images or 0),
        "fonts": int(fonts or 0),
    }
