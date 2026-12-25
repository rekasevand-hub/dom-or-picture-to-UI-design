"""FastAPI 应用：局域网 Web 工作台后端（REST + SSE），不含前端页面。"""

from __future__ import annotations

import asyncio
import functools
import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from starlette.concurrency import run_in_threadpool

from src.app.version import app_version

from . import __version__, auth
from .artifacts import (
    ArtifactError,
    build_bundle_zip,
    build_result_summary,
    list_artifacts,
    load_report,
    media_type_for_path,
    resolve_artifact_path,
)
from .config import (
    PROJECT_ROOT,
    WorkbenchConfig,
    exception_for_output,
    redact_for_output,
)
from .db import JOB_STATUSES, TERMINAL_STATUSES, WorkbenchDB
from .events import EventLog, SSE_HEADERS, format_sse, parse_last_event_id
from .plugin_package import build_plugin_zip_bytes, plugin_build_info
from .plugin_package import read_bridge_build as read_plugin_bridge_build
from .feedback import (
    append_feedback_jsonl,
    build_feedback_record,
    normalize_feedback_payload,
    resolve_feedback_sha256,
)
from .schemas import (
    ALL_TOOLS,
    HYBRID_PRESETS,
    HYBRID_TIERS,
    STAGE_LABELS,
    LoginRequest,
    WorkbenchInputError,
    normalize_image_job_options,
    normalize_page_job_options,
    normalize_submitted_by,
    parse_bool,
    validate_image_bytes,
    validate_url,
)
from .services import SERVICE_SPECS, ServiceManager, ServiceStartError, probe_all
from .worker import JobWorker

SANDBOX_CSP = (
    "sandbox allow-same-origin; default-src 'self' data: blob:; "
    "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; script-src 'none'; object-src 'none'"
)


PLUGIN_IMPORT_STEPS = [
    "解压插件包到本地新目录（内含 manifest.json / code.js / ui.html / README.txt）。",
    "打开 Figma Desktop → 菜单 Plugins → Development → Import plugin from manifest...，选择目录中的 manifest.json。",
    "运行插件，点击「导入 Figma 计划包（.figma-plan.json）」选择工作台下载的计划包，1~2 秒原生落画布。",
]


def _plugin_download_url(config_obj: WorkbenchConfig) -> str:
    return config_obj.plugin_download_url or "/api/plugin/download"


def _plugin_public_info(config_obj: WorkbenchConfig) -> dict[str, Any]:
    """轻量插件信息（不现场压 zip，供 /api/health 与 /api/meta 高频调用）。"""
    build = read_plugin_bridge_build(PROJECT_ROOT)
    return {
        "bridge_build": build,
        "filename": f"figma-workbench-plugin-{build}.zip",
        "download_url": _plugin_download_url(config_obj),
        "local_url": "/api/plugin/download",
        "source": config_obj.plugin_download_source,
        "allowed_domains": "none",
    }


# ── 通用工具 ──────────────────────────────────────────────────────────────


def _parse_request_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _write_job_json(job_dir: Path, job: dict[str, Any]) -> None:
    try:
        snapshot = dict(job)
        snapshot["request"] = _parse_request_json(job.get("request_json"))
        raw_summary = snapshot.get("result_summary_json")
        if raw_summary:
            try:
                snapshot["result_summary"] = json.loads(raw_summary)
            except ValueError:
                snapshot["result_summary"] = None
        (Path(job_dir) / "job.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


def _public_request(job: dict[str, Any]) -> dict[str, Any]:
    request = _parse_request_json(job.get("request_json"))
    public: dict[str, Any] = {}
    for key in (
        "route",
        "tool",
        "preset",
        "tier",
        "input_filename",
        "generate_twice",
        "strict_ir",
        "reuse_of",
    ):
        if key in request and request.get(key) not in (None, ""):
            public[key] = request.get(key)
    if request.get("url"):
        public["url"] = redact_for_output(str(request.get("url")))
    public["has_image"] = bool(request.get("image_path") or job.get("upload_path"))
    return public


def _serialize_job(
    job: dict[str, Any],
    db: WorkbenchDB,
    *,
    include_artifacts: bool = False,
    include_request: bool = True,
) -> dict[str, Any]:
    summary = None
    raw_summary = job.get("result_summary_json")
    if raw_summary:
        try:
            summary = json.loads(raw_summary)
        except ValueError:
            summary = None
    payload: dict[str, Any] = {
        "id": job["id"],
        "kind": job["kind"],
        "route": job["route"],
        "tool": job["tool"],
        "preset": job.get("preset"),
        "tier": job.get("tier"),
        "submitted_by": job.get("submitted_by"),
        "source_ip_hash": job.get("source_ip_hash"),
        "status": job["status"],
        "stage": job["stage"],
        "stage_label": STAGE_LABELS.get(job["stage"], job["stage"]),
        "cancel_requested": bool(job.get("cancel_requested")),
        "queue_position": db.queue_position(job),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "exit_code": job.get("exit_code"),
        "error": redact_for_output(job["error"]) if job.get("error") else None,
        "parent_job_id": job.get("parent_job_id"),
        "reuse_of": job.get("reuse_of"),
        "result_summary": summary,
        "feedback": db.get_feedback(job["id"]),
    }
    if include_request:
        payload["request"] = _public_request(job)
    if include_artifacts:
        payload["artifacts"] = list_artifacts(job["job_dir"], job_id=job["id"])
    return payload


def _sniff_upload(data: bytes, max_bytes: int) -> str:
    return validate_image_bytes(data, max_bytes)


def _save_upload(cfg: WorkbenchConfig, data: bytes, ext: str) -> Path:
    cfg.uploads_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.uploads_dir / f"{uuid.uuid4().hex}.{ext}"
    target.write_bytes(data)
    return target


def _form_value(form: Any, key: str, default: Any = None) -> Any:
    value = form.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return default


def create_app(
    config: WorkbenchConfig | None = None,
    *,
    command_builder: Callable[[dict[str, Any], WorkbenchConfig], list[str]] | None = None,
    preflight_fn: Callable[[dict[str, Any], WorkbenchConfig], dict[str, Any]] | None = None,
) -> FastAPI:
    cfg = config or WorkbenchConfig.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.ensure_dirs()
        lock = FileLock(str(cfg.lock_path), timeout=0)
        try:
            lock.acquire(timeout=0)
        except FileLockTimeout as exc:
            raise RuntimeError(
                f"工作台已在运行：数据目录已被锁定（{cfg.lock_path.name}）"
            ) from exc
        app.state.lock = lock
        db = WorkbenchDB(cfg.db_path)
        event_log = EventLog(db)
        recovered = event_log.recover_interrupted()
        services = ServiceManager(cfg)
        worker = JobWorker(
            db,
            cfg,
            command_builder=command_builder,
            preflight_fn=preflight_fn,
        )
        app.state.db = db
        app.state.event_log = event_log
        app.state.services = services
        app.state.worker = worker
        app.state.recovered_jobs = [job["id"] for job in recovered]
        app.state.started_at = time.time()
        worker.start()
        try:
            yield
        finally:
            try:
                worker.stop()
            finally:
                try:
                    services.shutdown()
                finally:
                    try:
                        db.close()
                    except Exception:
                        pass
                    try:
                        lock.release()
                    except Exception:
                        pass

    app = FastAPI(
        title="Figma Auto Agent Workbench",
        description="v3.0 LAN Web 工作台后端：单车道异步任务队列",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.command_builder = command_builder
    app.state.preflight_fn = preflight_fn
    app.state.db = None
    app.state.event_log = None
    app.state.services = None
    app.state.worker = None

    def require_auth(request: Request) -> None:
        config_obj = request.app.state.config
        if auth.token_required(config_obj) and not auth.is_authenticated(config_obj, request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="需要访问口令（请先登录或携带 Bearer token）",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def _state(request: Request) -> tuple[WorkbenchConfig, WorkbenchDB, EventLog, JobWorker, ServiceManager]:
        return (
            request.app.state.config,
            request.app.state.db,
            request.app.state.event_log,
            request.app.state.worker,
            request.app.state.services,
        )

    def _check_queue_capacity(db: WorkbenchDB, config_obj: WorkbenchConfig) -> None:
        queued = db.count_by_status("queued")
        if queued >= config_obj.max_queue:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"排队任务已达上限（{config_obj.max_queue}），请稍后再试",
                headers={"Retry-After": "5"},
            )

    def _create_job(
        request: Request,
        *,
        kind: str,
        route: str,
        tool: str,
        preset: str | None,
        tier: str | None,
        request_payload: dict[str, Any],
        upload_path: str | None,
        submitted_by: Any,
        parent_job_id: str | None = None,
        reuse_of: str | None = None,
    ) -> dict[str, Any]:
        config_obj, db, event_log, worker, _services = _state(request)
        _check_queue_capacity(db, config_obj)
        cfg_uploads = config_obj.uploads_dir
        cfg_jobs = config_obj.jobs_dir
        for _attempt in range(5):
            job_id = uuid.uuid4().hex[:12]
            if db.get_job(job_id) is None:
                break
        else:  # pragma: no cover
            raise HTTPException(status_code=500, detail="无法生成唯一任务 ID")
        job_dir = cfg_jobs / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        cfg_uploads.mkdir(parents=True, exist_ok=True)
        payload = dict(request_payload)
        payload.setdefault("route", route)
        payload.setdefault("tool", tool)
        if preset is not None:
            payload["preset"] = preset
        if tier is not None:
            payload["tier"] = tier
        if reuse_of:
            payload["reuse_of"] = reuse_of
        (job_dir / "request.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (job_dir / "stdout.log").touch(exist_ok=True)
        (job_dir / "stderr.log").touch(exist_ok=True)
        client_host = auth.client_ip(request)
        job = db.insert_job(
            {
                "id": job_id,
                "kind": kind,
                "route": route,
                "tool": tool,
                "preset": preset,
                "tier": tier,
                "submitted_by": normalize_submitted_by(submitted_by),
                "source_ip_hash": auth.hash_client_ip(client_host),
                "status": "queued",
                "stage": "queued",
                "request_json": json.dumps(payload, ensure_ascii=False),
                "job_dir": str(job_dir),
                "upload_path": upload_path,
                "parent_job_id": parent_job_id,
                "reuse_of": reuse_of,
            }
        )
        _write_job_json(job_dir, job)
        event_log.emit(
            job,
            "status",
            {"status": "queued", "stage": "queued", "message": "任务已进入队列"},
        )
        event_log.emit(
            job,
            "stage",
            {
                "stage": "queued",
                "label": STAGE_LABELS["queued"],
                "message": "任务已进入队列",
            },
        )
        # 先序列化 queued 快照再唤醒 worker，避免 201 响应因竞态变成 running
        payload_out = _serialize_job(job, db, include_artifacts=True)
        worker.notify()
        return payload_out

    # ── 健康检查 & 元数据（公开） ────────────────────────────────────────
    @app.get("/api/health")
    async def health(request: Request) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        db: WorkbenchDB = request.app.state.db
        services_probe = await run_in_threadpool(probe_all, config_obj)
        running_job = await run_in_threadpool(db.get_running_job)
        queued = await run_in_threadpool(db.count_by_status, "queued")
        client_host = auth.client_ip(request)
        return {
            "status": "ok",
            "version": __version__,
            "app_version": app_version(),
            "lan_mode": config_obj.lan_mode,
            "client_is_local": auth.is_loopback_ip(client_host),
            "figma_headless": config_obj.figma_headless,
            "figma_emitter": config_obj.figma_emitter,
            "figma_plugin": _plugin_public_info(config_obj),
            "bind": {"host": config_obj.host, "port": config_obj.port},
            "urls": config_obj.advertised_urls(),
            "auth_required": config_obj.auth_required,
            "queue": {
                "running_job_id": running_job["id"] if running_job else None,
                "running_stage": running_job["stage"] if running_job else None,
                "queued": queued,
                "max_queue": config_obj.max_queue,
            },
            "services": services_probe,
            "managed_services": request.app.state.services.managed_snapshot(),
            "uptime_seconds": round(time.time() - float(getattr(request.app.state, "started_at", time.time())), 1),
        }

    # ── 鉴权 ──────────────────────────────────────────────────────────────
    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        return {
            "auth_required": auth.token_required(config_obj),
            "authenticated": auth.is_authenticated(config_obj, request),
            "lan_mode": config_obj.lan_mode,
            "version": __version__,
        }

    @app.post("/api/auth/login")
    async def auth_login(
        payload: LoginRequest, request: Request, response: Response
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        if not auth.token_required(config_obj):
            return {"authenticated": True, "auth_required": False}
        if not auth.verify_token(config_obj, payload.token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="访问口令错误"
            )
        response.set_cookie(
            key=auth.SESSION_COOKIE,
            value=auth.session_value(str(config_obj.access_token)),
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"authenticated": True, "auth_required": True}

    @app.post("/api/auth/logout")
    async def auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(key=auth.SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/meta")
    async def meta(
        request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        return {
            "version": __version__,
            "app_version": app_version(),
            "tabs": [
                {
                    "id": "screenshot",
                    "label": "截图复刻",
                    "kind": "image",
                    "primary": True,
                    "default_mode": "hybrid",
                    "modes": [
                        {
                            "id": "hybrid",
                            "label": "Hybrid 可编辑原型",
                            "route": "hybrid",
                            "tools": ["figma", "axure"],
                            "presets": list(HYBRID_PRESETS),
                            "tiers": list(HYBRID_TIERS),
                        },
                        {
                            "id": "omni-cv",
                            "label": "Omni-CV 纯视觉重建",
                            "route": "omni-cv",
                            "tools": ["figma", "axure", "svg"],
                        },
                    ],
                },
                {
                    "id": "webpage",
                    "label": "网页零 Token 直出",
                    "kind": "url",
                    "primary": False,
                    "default_mode": "dom",
                    "modes": [
                        {
                            "id": "dom",
                            "label": "DOM 直出",
                            "route": "dom",
                            "tools": ["figma", "axure", "svg"],
                        }
                    ],
                },
            ],
            "tools": list(ALL_TOOLS),
            "routes": ["hybrid", "omni-cv", "dom"],
            "hybrid": {
                "presets": list(HYBRID_PRESETS),
                "tiers": list(HYBRID_TIERS),
            },
            "services": list(SERVICE_SPECS.keys()),
            "auth_required": config_obj.auth_required,
            "figma_headless": config_obj.figma_headless,
            "figma_emitter": config_obj.figma_emitter,
            "figma_plugin": _plugin_public_info(config_obj),
            "limits": {
                "max_upload_bytes": config_obj.max_upload_bytes,
                "max_queue": config_obj.max_queue,
            },
        }

    # ── Figma 本地插件包分发（v3.1.0：COS 优先 / 本地实时打包兜底） ────────
    @app.get("/api/plugin/info")
    async def plugin_info(
        request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        try:
            meta = await run_in_threadpool(plugin_build_info, PROJECT_ROOT)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"插件包信息不可用：{exception_for_output(exc)}") from exc
        return {
            **meta,
            "download_url": _plugin_download_url(config_obj),
            "local_url": "/api/plugin/download",
            "source": config_obj.plugin_download_source,
            "allowed_domains": "none",
            "desktop_only": True,
            "import_steps": list(PLUGIN_IMPORT_STEPS),
        }

    @app.get("/api/plugin/download")
    async def plugin_download(request: Request, _: None = Depends(require_auth)):
        config_obj: WorkbenchConfig = request.app.state.config
        if config_obj.plugin_download_url:
            return RedirectResponse(url=config_obj.plugin_download_url, status_code=302)
        try:
            payload, meta = await run_in_threadpool(build_plugin_zip_bytes, PROJECT_ROOT)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"插件包打包失败：{exception_for_output(exc)}") from exc
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{meta["filename"]}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    # ── 前置服务（宿主机本机专享启动） ────────────────────────────────────
    @app.post("/api/services/{name}/start")
    async def service_start(
        name: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        if name not in SERVICE_SPECS:
            raise HTTPException(status_code=404, detail=f"未知服务: {name}")
        client_host = auth.client_ip(request)
        if not auth.is_loopback_ip(client_host) and not config_obj.allow_remote_service_control:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅允许宿主机本机（127.0.0.1）启动前置服务；局域网客户端请让宿主机同事操作",
            )
        try:
            return await run_in_threadpool(request.app.state.services.start, name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"未知服务: {name}") from exc
        except ServiceStartError as exc:
            raise HTTPException(
                status_code=503, detail=redact_for_output(str(exc))
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500, detail=exception_for_output(exc)
            ) from exc

    # ── 任务提交 ──────────────────────────────────────────────────────────
    @app.post("/api/jobs", status_code=status.HTTP_201_CREATED)
    async def create_job(
        request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type in {"multipart/form-data", "application/x-www-form-urlencoded"}:
            try:
                form = await request.form()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=422, detail=f"表单解析失败: {type(exc).__name__}") from exc
            upload = None
            for field_name in ("image", "file", "screenshot"):
                candidate = form.get(field_name)
                if candidate is not None and hasattr(candidate, "read"):
                    upload = candidate
                    break
            if upload is None:
                raise HTTPException(
                    status_code=422, detail="缺少上传文件字段（image / file / screenshot）"
                )
            data = await upload.read(config_obj.max_upload_bytes + 1)
            try:
                ext = _sniff_upload(data, config_obj.max_upload_bytes)
                options = normalize_image_job_options(
                    route=_form_value(form, "route"),
                    tool=_form_value(form, "tool"),
                    preset=_form_value(form, "preset"),
                    tier=_form_value(form, "tier"),
                    generate_twice=_form_value(form, "generate_twice", False),
                    strict_ir=_form_value(form, "strict_ir", False),
                )
            except WorkbenchInputError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            saved = _save_upload(config_obj, data, ext)
            original_name = Path(str(getattr(upload, "filename", "") or "image")).name[:120]
            payload: dict[str, Any] = {
                "route": options["route"],
                "tool": options["tool"],
                "preset": options["preset"],
                "tier": options["tier"],
                "generate_twice": options["generate_twice"],
                "strict_ir": options["strict_ir"],
                "image_path": str(saved),
                "input_filename": original_name,
            }
            return _create_job(
                request,
                kind="image",
                route=options["route"],
                tool=options["tool"],
                preset=options["preset"],
                tier=options["tier"],
                request_payload=payload,
                upload_path=str(saved),
                submitted_by=_form_value(form, "submitted_by", "anonymous"),
            )

        if content_type == "application/json" or content_type.endswith("+json"):
            try:
                body = await request.json()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=422, detail="请求体不是合法 JSON") from exc
            if not isinstance(body, dict):
                raise HTTPException(status_code=422, detail="JSON 请求体必须是对象")
            has_url = bool(body.get("url"))
            has_local_path = bool(body.get("image_path"))
            if has_url and has_local_path:
                raise HTTPException(status_code=422, detail="url 与 image_path 只能提供一个")
            if has_url:
                try:
                    url = validate_url(body.get("url"))
                    options = normalize_page_job_options(
                        route=body.get("route"),
                        tool=body.get("tool"),
                        strict_ir=body.get("strict_ir", False),
                    )
                except WorkbenchInputError as exc:
                    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
                payload = {
                    "route": options["route"],
                    "tool": options["tool"],
                    "strict_ir": options["strict_ir"],
                    "url": url,
                }
                return _create_job(
                    request,
                    kind="url",
                    route=options["route"],
                    tool=options["tool"],
                    preset=None,
                    tier=None,
                    request_payload=payload,
                    upload_path=None,
                    submitted_by=body.get("submitted_by", "anonymous"),
                )
            if has_local_path:
                if not config_obj.allow_local_paths:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=(
                            "默认禁止通过 image_path 读取宿主机文件；请使用 multipart/form-data 上传截图"
                            "（本机调试需显式设置 WORKBENCH_ALLOW_LOCAL_PATHS=1）"
                        ),
                    )
                if not auth.is_loopback_ip(auth.client_ip(request)):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="仅宿主机本机（127.0.0.1）允许使用 image_path 调试",
                    )
                source = Path(str(body.get("image_path"))).expanduser()
                if not source.is_absolute():
                    source = (PROJECT_ROOT / source).resolve()
                if not source.is_file():
                    raise HTTPException(status_code=404, detail="image_path 指定的文件不存在")
                try:
                    if source.stat().st_size > config_obj.max_upload_bytes:
                        raise WorkbenchInputError(
                            "图片超过大小上限", status_code=413
                        )
                    data = source.read_bytes()
                    ext = _sniff_upload(data, config_obj.max_upload_bytes)
                    options = normalize_image_job_options(
                        route=body.get("route"),
                        tool=body.get("tool"),
                        preset=body.get("preset"),
                        tier=body.get("tier"),
                        generate_twice=body.get("generate_twice", False),
                        strict_ir=body.get("strict_ir", False),
                    )
                except WorkbenchInputError as exc:
                    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
                except OSError as exc:
                    raise HTTPException(
                        status_code=422, detail=f"读取 image_path 失败: {type(exc).__name__}"
                    ) from exc
                saved = _save_upload(config_obj, data, ext)
                payload = {
                    "route": options["route"],
                    "tool": options["tool"],
                    "preset": options["preset"],
                    "tier": options["tier"],
                    "generate_twice": options["generate_twice"],
                    "strict_ir": options["strict_ir"],
                    "image_path": str(saved),
                    "input_filename": source.name[:120],
                }
                return _create_job(
                    request,
                    kind="image",
                    route=options["route"],
                    tool=options["tool"],
                    preset=options["preset"],
                    tier=options["tier"],
                    request_payload=payload,
                    upload_path=str(saved),
                    submitted_by=body.get("submitted_by", "anonymous"),
                )
            raise HTTPException(
                status_code=422, detail="需要提供 url（网页任务）或 image_path（本机调试）"
            )

        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="仅支持 multipart/form-data（上传截图）或 application/json（网页 URL）",
        )

    # ── 任务查询 ──────────────────────────────────────────────────────────
    @app.get("/api/jobs")
    async def list_jobs(
        request: Request,
        status_filter: str | None = Query(default=None, alias="status"),
        submitted_by: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        _: None = Depends(require_auth),
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        if status_filter and status_filter not in JOB_STATUSES:
            raise HTTPException(status_code=422, detail=f"未知任务状态: {status_filter}")
        jobs, total = await run_in_threadpool(
            functools.partial(
                db.list_jobs,
                status=status_filter,
                submitted_by=submitted_by,
                limit=limit,
                offset=offset,
            )
        )
        return {
            "jobs": [_serialize_job(job, db) for job in jobs],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    @app.get("/api/jobs/{job_id}")
    async def get_job(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return _serialize_job(job, db, include_artifacts=True)

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        event_log: EventLog = request.app.state.event_log
        worker: JobWorker = request.app.state.worker
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if job["status"] in TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail="任务已处于终态，无法取消")
        if job["status"] == "queued":
            updated, _event = await run_in_threadpool(event_log.cancel_queued, job_id)
            if updated is not None:
                _write_job_json(Path(updated["job_dir"]), updated)
                return _serialize_job(updated, db, include_artifacts=True)
            # 可能刚被 worker 取走
            job = await run_in_threadpool(db.get_job, job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="任务不存在")
            if job["status"] in TERMINAL_STATUSES:
                raise HTTPException(status_code=409, detail="任务已处于终态，无法取消")
        updated = await run_in_threadpool(db.request_cancel_running, job_id)
        worker.request_cancel(job_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        _write_job_json(Path(updated["job_dir"]), updated)
        return _serialize_job(updated, db, include_artifacts=True)

    @app.post("/api/jobs/{job_id}/retry", status_code=status.HTTP_201_CREATED)
    async def retry_job(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj, db, _event_log, _worker, _services = _state(request)
        original = await run_in_threadpool(db.get_job, job_id)
        if original is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        submitted_by = original.get("submitted_by")
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        body: dict[str, Any] = {}
        if content_type == "application/json":
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:  # noqa: BLE001
                body = {}
        if body.get("submitted_by") is not None:
            submitted_by = body.get("submitted_by")
        req_payload = dict(_parse_request_json(original.get("request_json")))
        if original.get("kind") == "reuse":
            source_id = str(original.get("reuse_of") or "")
            source_job = await run_in_threadpool(db.get_job, source_id)
            if source_job is None:
                raise HTTPException(status_code=409, detail="复用源任务不存在，无法重试")
            image_path = str(req_payload.get("image_path") or "")
            if not image_path or not Path(image_path).is_file():
                raise HTTPException(status_code=409, detail="原输入图片已不存在，无法重试")
            return _create_job(
                request,
                kind="reuse",
                route="hybrid",
                tool=str(original["tool"]),
                preset=original.get("preset"),
                tier=original.get("tier"),
                request_payload=req_payload,
                upload_path=original.get("upload_path") or image_path,
                submitted_by=submitted_by,
                parent_job_id=original["id"],
                reuse_of=source_id,
            )
        if original.get("kind") == "url":
            url = req_payload.get("url")
            if not url:
                raise HTTPException(status_code=409, detail="原任务缺少 URL，无法重试")
            try:
                validate_url(url)
            except WorkbenchInputError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            return _create_job(
                request,
                kind="url",
                route=str(original["route"]),
                tool=str(original["tool"]),
                preset=None,
                tier=None,
                request_payload=req_payload,
                upload_path=None,
                submitted_by=submitted_by,
                parent_job_id=original["id"],
            )
        image_path = str(req_payload.get("image_path") or original.get("upload_path") or "")
        if not image_path or not Path(image_path).is_file():
            raise HTTPException(status_code=409, detail="原输入图片已不存在，无法重试")
        return _create_job(
            request,
            kind="image",
            route=str(original["route"]),
            tool=str(original["tool"]),
            preset=original.get("preset"),
            tier=original.get("tier"),
            request_payload=req_payload,
            upload_path=original.get("upload_path") or image_path,
            submitted_by=submitted_by,
            parent_job_id=original["id"],
        )

    @app.post("/api/jobs/{job_id}/reuse", status_code=status.HTTP_201_CREATED)
    async def reuse_job(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        source = await run_in_threadpool(db.get_job, job_id)
        if source is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if source["route"] != "hybrid":
            raise HTTPException(status_code=409, detail="只有 hybrid 任务支持零 LLM 复用")
        if source["status"] != "succeeded":
            raise HTTPException(status_code=409, detail="只有已成功的 hybrid 任务支持零 LLM 复用")
        source_request = _parse_request_json(source.get("request_json"))
        source_out = Path(source["job_dir"]) / "out"
        missing = [
            name
            for name in ("grounding_pack.json", "hybrid_report.json", "final.html")
            if not (source_out / name).is_file()
        ]
        if missing:
            raise HTTPException(
                status_code=409,
                detail="源任务缺少复用必需产物: " + " / ".join(missing),
            )
        image_path = str(source_request.get("image_path") or source.get("upload_path") or "")
        if not image_path or not Path(image_path).is_file():
            raise HTTPException(status_code=409, detail="源任务输入图片不存在，无法复用")
        body: dict[str, Any] = {}
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type == "application/json":
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:  # noqa: BLE001
                body = {}
        new_tool = str(body.get("tool") or source["tool"]).strip().lower()
        if new_tool not in ("figma", "axure"):
            raise HTTPException(status_code=422, detail="reuse 的 tool 只支持 figma / axure")
        submitted_by = body.get("submitted_by", source.get("submitted_by") or "anonymous")
        payload: dict[str, Any] = {
            "route": "hybrid",
            "tool": new_tool,
            "preset": source.get("preset") or source_request.get("preset") or "fast",
            "tier": source.get("tier"),
            "image_path": image_path,
            "input_filename": source_request.get("input_filename")
            or Path(image_path).name,
            "reuse_of": source["id"],
            "generate_twice": (
                parse_bool(body.get("generate_twice", source_request.get("generate_twice", False)))
                if new_tool == "axure"
                else False
            ),
            "strict_ir": parse_bool(source_request.get("strict_ir", False)),
        }
        return _create_job(
            request,
            kind="reuse",
            route="hybrid",
            tool=new_tool,
            preset=payload["preset"],
            tier=payload.get("tier"),
            request_payload=payload,
            upload_path=source.get("upload_path") or image_path,
            submitted_by=submitted_by,
            parent_job_id=source["id"],
            reuse_of=source["id"],
        )

    # ── SSE 事件流 ────────────────────────────────────────────────────────
    @app.get("/api/jobs/{job_id}/events")
    async def job_events(
        job_id: str,
        request: Request,
        last_event_id: int | None = Query(default=None),
        _: None = Depends(require_auth),
    ) -> StreamingResponse:
        config_obj: WorkbenchConfig = request.app.state.config
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        header_cursor = request.headers.get("last-event-id")
        if header_cursor is not None and str(header_cursor).strip():
            cursor = parse_last_event_id(header_cursor)
        else:
            cursor = max(0, int(last_event_id or 0))

        async def event_stream():
            nonlocal cursor
            last_emit = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                events = await run_in_threadpool(
                    functools.partial(
                        db.list_events, job_id, after_id=cursor, limit=200
                    )
                )
                for event in events:
                    yield format_sse(event)
                    cursor = max(cursor, int(event["id"]))
                if events:
                    last_emit = time.monotonic()
                    await asyncio.sleep(0)
                    continue
                current = await run_in_threadpool(db.get_job, job_id)
                if current is None:
                    break
                if current["status"] in TERMINAL_STATUSES:
                    max_id = await run_in_threadpool(db.max_event_id, job_id)
                    if cursor >= max_id:
                        break
                now = time.monotonic()
                if now - last_emit >= float(config_obj.sse_heartbeat_seconds):
                    yield ": heartbeat\n\n"
                    last_emit = now
                await asyncio.sleep(max(0.02, float(config_obj.sse_poll_seconds)))

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={**SSE_HEADERS, "Connection": "keep-alive"},
        )

    # ── 日志 / 报告 / 产物 / bundle ────────────────────────────────────────
    @app.get("/api/jobs/{job_id}/logs")
    async def job_logs(
        job_id: str,
        request: Request,
        stream: str = Query(default="stdout"),
        tail: int = Query(default=500, ge=1, le=5000),
        _: None = Depends(require_auth),
    ) -> dict[str, Any]:
        if stream not in {"stdout", "stderr"}:
            raise HTTPException(status_code=422, detail="stream 只支持 stdout / stderr")
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        log_path = Path(job["job_dir"]) / f"{stream}.log"
        lines: list[str] = []
        truncated = False
        if log_path.is_file():
            try:
                content = await run_in_threadpool(log_path.read_text, encoding="utf-8", errors="replace")
            except OSError:
                content = ""
            all_lines = content.splitlines()
            truncated = len(all_lines) > tail
            lines = [redact_for_output(line) for line in all_lines[-tail:]]
        return {
            "job_id": job_id,
            "stream": stream,
            "tail": tail,
            "truncated": truncated,
            "lines": lines,
            "text": "\n".join(lines),
        }

    @app.get("/api/jobs/{job_id}/report")
    async def job_report(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        try:
            report, source = await run_in_threadpool(load_report, job["job_dir"])
        except ArtifactError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if report is None:
            raise HTTPException(status_code=404, detail="报告尚未生成")
        summary = None
        raw_summary = job.get("result_summary_json")
        if raw_summary:
            try:
                summary = json.loads(raw_summary)
            except ValueError:
                summary = None
        if summary is None:
            summary = await run_in_threadpool(
                functools.partial(
                    build_result_summary,
                    job,
                    Path(job["job_dir"]) / "out",
                    exit_code=job.get("exit_code"),
                )
            )
        return {
            "job_id": job_id,
            "source": source,
            "result_summary": summary,
            "report": report,
        }

    @app.get("/api/jobs/{job_id}/artifacts")
    async def job_artifacts(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        artifacts = await run_in_threadpool(
            functools.partial(list_artifacts, job["job_dir"], job_id=job_id)
        )
        return {
            "job_id": job_id,
            "count": len(artifacts),
            "artifacts": artifacts,
        }

    @app.get("/api/jobs/{job_id}/artifacts/{artifact_path:path}")
    async def job_artifact_download(
        job_id: str,
        artifact_path: str,
        request: Request,
        download: bool = Query(default=False),
        _: None = Depends(require_auth),
    ) -> FileResponse:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        try:
            target = await run_in_threadpool(
                resolve_artifact_path, job["job_dir"], artifact_path
            )
        except ArtifactError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        media_type = media_type_for_path(target)
        headers = {"X-Content-Type-Options": "nosniff"}
        if media_type.startswith("text/html") or media_type.startswith("image/svg"):
            headers["Content-Security-Policy"] = SANDBOX_CSP
        filename = target.name if download else None
        return FileResponse(
            str(target),
            media_type=media_type,
            filename=filename,
            headers=headers,
        )

    @app.get("/api/jobs/{job_id}/bundle.zip")
    async def job_bundle(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> Response:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        try:
            payload = await run_in_threadpool(build_bundle_zip, job["job_dir"])
        except ArtifactError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{job_id}-bundle.zip"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    # ── 用户轻量反馈（赞 / 踩） ──────────────────────────────────────────
    @app.post("/api/jobs/{job_id}/feedback")
    async def submit_job_feedback(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        config_obj: WorkbenchConfig = request.app.state.config
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if job["status"] not in TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail="任务尚未结束，暂不能提交反馈")
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail="请求体不是合法 JSON") from exc
        try:
            normalized = normalize_feedback_payload(body)
        except WorkbenchInputError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        feedback = await run_in_threadpool(
            functools.partial(
                db.upsert_feedback,
                job_id,
                verdict=normalized["verdict"],
                tags=normalized["tags"],
                note=normalized["note"],
            )
        )
        sha256 = await run_in_threadpool(functools.partial(resolve_feedback_sha256, job, db))
        record = build_feedback_record(job=job, feedback=normalized, sha256=sha256)
        try:
            await run_in_threadpool(append_feedback_jsonl, config_obj.feedback_path, record)
        except OSError:
            pass
        return {"job_id": job_id, "feedback": feedback}

    @app.get("/api/jobs/{job_id}/feedback")
    async def get_job_feedback(
        job_id: str, request: Request, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        job = await run_in_threadpool(db.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        feedback = await run_in_threadpool(db.get_feedback, job_id)
        return {"job_id": job_id, "feedback": feedback}

    @app.get("/api/feedback")
    async def list_feedback(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        _: None = Depends(require_auth),
    ) -> dict[str, Any]:
        db: WorkbenchDB = request.app.state.db
        items, total = await run_in_threadpool(
            functools.partial(db.list_feedback, limit=limit)
        )
        return {"items": items, "total": total, "limit": limit}

    # ── v3.0.1 静态前端托管（零构建原生前端；不影响既有 /api/* 路由） ──
    static_dir = PROJECT_ROOT / "src" / "workbench" / "static"
    index_path = static_dir / "index.html"
    static_media_types = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".json": "application/json; charset=utf-8",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".woff2": "font/woff2",
    }

    @app.get("/", include_in_schema=False)
    async def frontend_index() -> FileResponse:
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="前端静态资源未安装")
        return FileResponse(
            str(index_path),
            media_type=static_media_types[".html"],
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @app.get("/static/{asset_path:path}", include_in_schema=False)
    async def frontend_static(asset_path: str) -> FileResponse:
        if not static_dir.is_dir():
            raise HTTPException(status_code=404, detail="前端静态资源未安装")
        try:
            base = static_dir.resolve()
            target = (static_dir / asset_path).resolve()
        except OSError as exc:
            raise HTTPException(status_code=404, detail="静态资源不存在") from exc
        if not target.is_relative_to(base) or not target.is_file():
            raise HTTPException(status_code=404, detail="静态资源不存在")
        media_type = static_media_types.get(target.suffix.lower())
        return FileResponse(
            str(target),
            media_type=media_type,
            headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return app
