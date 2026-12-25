"""单车道 FIFO 任务 Worker：子进程隔离 + 无侵入进度解析 + 进程树取消。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .artifacts import build_result_summary, kind_for_path, role_paths_present
from .config import (
    PROJECT_ROOT,
    WorkbenchConfig,
    exception_for_output,
    redact_for_output,
)
from .db import TERMINAL_STATUSES, WorkbenchDB
from .events import EventLog
from .preflight import run_preflight
from .schemas import STAGE_LABELS, derive_hybrid_preset

logger = logging.getLogger(__name__)

STAGE_ORDER = {
    "queued": 0,
    "preparing": 1,
    "perception": 2,
    "r1": 3,
    "loop": 4,
    "emit": 5,
    "done": 6,
}

_RESULT_REQUIRED_FILES = ("grounding_pack.json", "hybrid_report.json", "final.html")


def terminate_process_tree(pid: int, *, timeout: float = 2.0) -> None:
    """跨平台终止整个进程树：先 terminate，超时后 kill。"""
    try:
        import psutil
    except Exception:  # pragma: no cover
        return
    try:
        parent = psutil.Process(int(pid))
    except psutil.Error:
        return
    try:
        children = parent.children(recursive=True)
    except psutil.Error:
        children = []
    procs = list(children) + [parent]
    for proc in procs:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=timeout)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            pass
    if alive:
        psutil.wait_procs(alive, timeout=timeout)


def _parse_request(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("request_json")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_engine_command(job: dict[str, Any], config: WorkbenchConfig) -> list[str]:
    """把任务记录翻译成现有 CLI 参数（不碰 src/main.py）。"""
    request = _parse_request(job)
    route = str(job.get("route") or "")
    tool = str(job.get("tool") or "")
    out_dir = Path(job["job_dir"]) / "out"
    cmd: list[str] = [sys.executable, "-u", "-m", "src.main"]
    reuse = bool(job.get("reuse_of")) or job.get("kind") == "reuse"

    if reuse:
        image_path = request.get("image_path") or job.get("upload_path")
        cmd.extend(
            [
                "--route",
                "hybrid",
                "--tool",
                tool,
                "--image",
                str(image_path),
                "--output-dir",
                str(out_dir),
            ]
        )
        tier = job.get("tier") or request.get("tier")
        preset = str(job.get("preset") or request.get("preset") or "").strip().lower()
        if not preset:
            preset = derive_hybrid_preset(tier)
        cmd.extend(["--hybrid-preset", preset])
        if tier:
            cmd.extend(["--tier", str(tier)])
        cmd.append("--hybrid-reuse")
        if request.get("generate_twice") and tool == "axure":
            cmd.append("--generate-twice")
        if request.get("strict_ir"):
            cmd.append("--strict-ir")
        return cmd

    if job.get("kind") == "url" or request.get("url"):
        cmd.extend(
            [
                "--url",
                str(request.get("url") or ""),
                "--route",
                "dom",
                "--tool",
                tool,
                "--output-dir",
                str(out_dir),
            ]
        )
        if request.get("strict_ir"):
            cmd.append("--strict-ir")
        return cmd

    cmd.extend(
        [
            "--image",
            str(request.get("image_path") or ""),
            "--route",
            route,
            "--tool",
            tool,
            "--output-dir",
            str(out_dir),
        ]
    )
    if route == "hybrid":
        if not tool:
            raise ValueError("hybrid 任务缺少 tool")
        tier = job.get("tier") or request.get("tier")
        preset = str(job.get("preset") or request.get("preset") or "").strip().lower()
        if not preset:
            preset = derive_hybrid_preset(tier)
        cmd.extend(["--hybrid-preset", preset])
        if tier:
            cmd.extend(["--tier", str(tier)])
        if request.get("generate_twice") and tool == "axure":
            cmd.append("--generate-twice")
    if request.get("strict_ir"):
        cmd.append("--strict-ir")
    return cmd


def build_engine_env(
    job: dict[str, Any],
    config: WorkbenchConfig,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """子进程环境：v3.1.0 起为 tool == "figma" 注入配置的无头发射器（默认 plan）。"""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUNBUFFERED"] = "1"
    if str(job.get("tool") or "").strip().lower() == "figma":
        env["FIGMA_EMITTER"] = str(getattr(config, "figma_emitter", "plan") or "plan")
    return env


def _copy_reuse_inputs(src_out: Path, dst_out: Path) -> None:
    """把源任务复用所需产物复制到新任务目录（保留 assets 相对资源）。"""
    dst_out.mkdir(parents=True, exist_ok=True)
    for name in (*_RESULT_REQUIRED_FILES, "ocr_truth.json", "reference_ruler.png"):
        source = src_out / name
        if source.is_file():
            shutil.copy2(source, dst_out / name)
    assets = src_out / "assets"
    if assets.is_dir():
        shutil.copytree(assets, dst_out / "assets", dirs_exist_ok=True)


def _write_job_snapshot(job_dir: Path, job: dict[str, Any]) -> None:
    try:
        snapshot = dict(job)
        snapshot["request"] = _parse_request(job)
        summary_raw = snapshot.get("result_summary_json")
        if summary_raw:
            try:
                snapshot["result_summary"] = json.loads(summary_raw)
            except ValueError:
                snapshot["result_summary"] = None
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "job.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


class JobWorker:
    """全局单车道 FIFO Worker 线程。"""

    def __init__(
        self,
        db: WorkbenchDB,
        config: WorkbenchConfig,
        *,
        command_builder: Callable[[dict[str, Any], WorkbenchConfig], list[str]] | None = None,
        preflight_fn: Callable[[dict[str, Any], WorkbenchConfig], dict[str, Any]] | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.event_log = EventLog(db)
        self.command_builder = command_builder or build_engine_command
        self.preflight_fn = preflight_fn or run_preflight
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._active_lock = threading.Lock()
        self._active_job_id: str | None = None
        self._active_proc: subprocess.Popen[Any] | None = None
        self._active_cancel = threading.Event()
        self._thread: threading.Thread | None = None

    # ── 生命周期 ──────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="workbench-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 6.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            if thread.is_alive():
                with self._active_lock:
                    proc = self._active_proc
                if proc is not None and proc.poll() is None:
                    terminate_process_tree(proc.pid)
                thread.join(timeout=2.0)
        self._thread = None

    def notify(self) -> None:
        self._wake.set()

    @property
    def active_job_id(self) -> str | None:
        with self._active_lock:
            return self._active_job_id

    def request_cancel(self, job_id: str) -> bool:
        with self._active_lock:
            if self._active_job_id == str(job_id):
                self._active_cancel.set()
                return True
        return False

    # ── 主循环 ────────────────────────────────────────────────────────────
    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.db.claim_next_queued()
            except Exception:
                time.sleep(0.4)
                continue
            if job is None:
                self._wake.wait(timeout=0.4)
                self._wake.clear()
                continue
            try:
                self._execute_job(job)
            except Exception as exc:  # noqa: BLE001 - 兜底防线：不丢任务
                logger.error(
                    "任务执行异常（job_id=%s）: %s",
                    job.get("id"),
                    exception_for_output(exc),
                )
                self._finish_safely_failed(job, exc)
            finally:
                self._clear_active()

    def _clear_active(self) -> None:
        with self._active_lock:
            self._active_job_id = None
            self._active_proc = None
        self._active_cancel.clear()

    def _finish_safely_failed(self, job: dict[str, Any], exc: BaseException) -> None:
        try:
            current = self.db.get_job(job["id"])
            if current and current.get("status") not in TERMINAL_STATUSES:
                message = exception_for_output(exc)
                updated, _event = self.event_log.finish(
                    job["id"],
                    job_dir=job.get("job_dir"),
                    status="failed",
                    exit_code=None,
                    error=message,
                    result_summary=None,
                )
                if updated:
                    _write_job_snapshot(Path(job["job_dir"]), updated)
        except Exception:
            pass

    # ── 单任务执行 ────────────────────────────────────────────────────────
    def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        job_dir = Path(job["job_dir"])
        out_dir = job_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        route = str(job.get("route") or "")
        tool = str(job.get("tool") or "")
        reuse = bool(job.get("reuse_of")) or job.get("kind") == "reuse"

        stage_lock = threading.Lock()
        current_stage = {"value": str(job.get("stage") or "preparing")}
        seen_roles: dict[str, str] = {}
        stderr_tail: list[str] = []

        # 入运行态事件（DB 已由 claim_next_queued 置 running/preparing）
        self.event_log.emit(
            job, "status", {"status": "running", "stage": current_stage["value"], "message": "任务开始执行"}
        )
        self.event_log.emit(
            job,
            "stage",
            {
                "stage": current_stage["value"],
                "label": STAGE_LABELS.get(current_stage["value"], current_stage["value"]),
                "message": "任务开始执行",
            },
        )

        def advance_stage(stage: str, message: str | None = None) -> None:
            clean_message = redact_for_output(message) if message else None
            with stage_lock:
                current = current_stage["value"]
                if STAGE_ORDER.get(stage, 0) < STAGE_ORDER.get(current, 0):
                    if clean_message:
                        self.event_log.emit(
                            job,
                            "stage",
                            {
                                "stage": current,
                                "label": STAGE_LABELS.get(current, current),
                                "message": clean_message,
                            },
                        )
                    return
                if stage == current:
                    if clean_message:
                        self.event_log.emit(
                            job,
                            "stage",
                            {
                                "stage": stage,
                                "label": STAGE_LABELS.get(stage, stage),
                                "message": clean_message,
                            },
                        )
                    return
                current_stage["value"] = stage
                job["stage"] = stage
                self.db.update_job(job_id, stage=stage)
                self.event_log.emit(
                    job,
                    "stage",
                    {
                        "stage": stage,
                        "label": STAGE_LABELS.get(stage, stage),
                        **({"message": clean_message} if clean_message else {}),
                    },
                )

        def finish_early(status: str, error: str, *, exit_code: int | None = None) -> None:
            clean_error = redact_for_output(error)
            advance_stage("done")
            updated, _event = self.event_log.finish(
                job_id,
                job_dir=job_dir,
                status=status,
                exit_code=exit_code,
                error=clean_error,
                result_summary=None,
            )
            if updated:
                _write_job_snapshot(job_dir, updated)

        # 1) 预检（防空烧）
        try:
            preflight = self.preflight_fn(job, self.config)
            if not isinstance(preflight, dict):
                preflight = {"ok": bool(preflight), "errors": []}
        except Exception as exc:  # noqa: BLE001
            preflight = {"ok": False, "errors": [exception_for_output(exc)]}
        if not preflight.get("ok"):
            errors = [str(item) for item in (preflight.get("errors") or []) if item]
            error = "前置依赖未就绪，已阻止任务启动（未产生模型费用）：" + (
                "；".join(errors) if errors else "未知原因"
            )
            finish_early("failed", error)
            return

        # 2) 复用：校验源产物并复制到本任务 out/
        if reuse:
            source_id = str(job.get("reuse_of") or "")
            source_job = self.db.get_job(source_id) if source_id else None
            if source_job is None:
                finish_early("failed", "复用失败：源任务不存在")
                return
            source_out = Path(source_job["job_dir"]) / "out"
            missing = [
                name for name in _RESULT_REQUIRED_FILES if not (source_out / name).is_file()
            ]
            if missing:
                finish_early(
                    "failed",
                    "复用失败：源任务缺少 " + " / ".join(missing) + "（无法零 LLM 复用）",
                )
                return
            try:
                _copy_reuse_inputs(source_out, out_dir)
            except OSError as exc:
                finish_early("failed", f"复用失败：复制源产物出错（{exception_for_output(exc)}）")
                return

        # 3) 构造命令
        try:
            cmd = self.command_builder(job, self.config)
        except Exception as exc:  # noqa: BLE001
            finish_early("failed", f"构造引擎命令失败：{exception_for_output(exc)}")
            return

        stdout_path = job_dir / "stdout.log"
        stderr_path = job_dir / "stderr.log"
        stdout_file = stdout_path.open("a", encoding="utf-8")
        stderr_file = stderr_path.open("a", encoding="utf-8")
        proc: subprocess.Popen[Any] | None = None

        def poll_artifacts() -> None:
            roles = role_paths_present(out_dir)
            for role, rel in roles.items():
                if role in seen_roles:
                    continue
                seen_roles[role] = rel
                path = out_dir / rel
                try:
                    size = int(path.stat().st_size)
                except OSError:
                    size = None
                self.event_log.emit(
                    job,
                    "artifact",
                    {
                        "role": role,
                        "path": rel,
                        "kind": kind_for_path(rel),
                        "size": size,
                        "url": f"/api/jobs/{job_id}/artifacts/{quote(rel, safe='/')}",
                    },
                )
            if reuse:
                return
            if route == "hybrid":
                if "final_html" in roles or (out_dir / "round1_browser.png").is_file():
                    advance_stage("r1")
                if (out_dir / "loop_r1").is_dir() or any(out_dir.glob("loop_r*_browser.png")):
                    advance_stage("loop")
                if (
                    any((out_dir / name).exists() for name in ("run_figma", "ax1", "ax2"))
                    or "hybrid_report" in roles
                    or "figma_export" in roles
                ):
                    advance_stage("emit")
            else:
                if (
                    any(
                        (out_dir / name).is_file()
                        for name in (
                            "12_design.json",
                            "prototype.rp",
                            "prototype.svg",
                            "manifest.json",
                        )
                    )
                    or (out_dir / "figma").is_dir()
                    or (out_dir / "run_figma").is_dir()
                ):
                    advance_stage("emit")

        def handle_marker(line: str) -> None:
            stripped = line.strip()
            if not stripped:
                return
            if stripped.startswith("[pack ]"):
                if "texts=" in stripped and "sections=" in stripped:
                    advance_stage("r1", stripped)
                else:
                    advance_stage("perception", stripped)
            elif stripped.startswith("[loop]"):
                advance_stage("loop", stripped)
            elif stripped.startswith("[emit]"):
                advance_stage("emit", stripped)
            elif stripped.startswith("[hybrid]"):
                advance_stage("emit", stripped)
            elif stripped.startswith(("[tier]", "[probe]", "[deprecated]")):
                advance_stage(current_stage["value"], stripped)

        def pump(
            stream: Any,
            log_file: Any,
            stream_name: str,
            lock: threading.Lock,
        ) -> None:
            try:
                for raw_line in iter(stream.readline, ""):
                    if not raw_line:
                        break
                    clean = redact_for_output(raw_line.rstrip("\r\n"))
                    with lock:
                        log_file.write(clean + "\n")
                        log_file.flush()
                    if stream_name == "stderr":
                        if clean.strip():
                            with lock:
                                stderr_tail.append(clean.strip()[:300])
                                if len(stderr_tail) > 8:
                                    del stderr_tail[0 : len(stderr_tail) - 8]
                    else:
                        try:
                            handle_marker(clean)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        try:
            env = build_engine_env(job, self.config)
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
        except Exception as exc:  # noqa: BLE001
            stdout_file.close()
            stderr_file.close()
            finish_early("failed", f"启动引擎进程失败：{exception_for_output(exc)}")
            return

        with self._active_lock:
            self._active_job_id = job_id
            self._active_proc = proc
            self._active_cancel.clear()
        self.db.update_job(job_id, pid=int(proc.pid or 0))
        _write_job_snapshot(job_dir, self.db.get_job(job_id) or job)

        # 复用任务无需感知/R1，直接进入发射阶段
        advance_stage("emit" if reuse else "perception")

        write_lock = threading.Lock()
        stdout_thread = threading.Thread(
            target=pump,
            args=(proc.stdout, stdout_file, "stdout", write_lock),
            name=f"workbench-out-{job_id}",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=pump,
            args=(proc.stderr, stderr_file, "stderr", write_lock),
            name=f"workbench-err-{job_id}",
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        cancel_mode: str | None = None
        next_poll = time.time() + 0.1
        next_cancel_check = time.time() + 0.3
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                if self._stop.is_set():
                    cancel_mode = "stop"
                    break
                if self._active_cancel.is_set():
                    cancel_mode = "cancel"
                    break
                now = time.time()
                if now >= next_cancel_check:
                    next_cancel_check = now + 0.3
                    try:
                        row = self.db.get_job(job_id)
                        if row and int(row.get("cancel_requested") or 0):
                            self._active_cancel.set()
                            cancel_mode = "cancel"
                            break
                    except Exception:
                        pass
                if now >= next_poll:
                    try:
                        poll_artifacts()
                    except Exception:
                        pass
                    next_poll = now + max(0.05, float(self.config.artifact_poll_seconds))
                if self._active_cancel.wait(timeout=0.08):
                    cancel_mode = "cancel"
                    break

            if cancel_mode is not None:
                terminate_process_tree(int(proc.pid or 0))
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass

            try:
                stdout_thread.join(timeout=5.0)
                stderr_thread.join(timeout=5.0)
            except Exception:
                pass
            try:
                poll_artifacts()
            except Exception:
                pass

            exit_code = proc.returncode
            if cancel_mode == "stop":
                status = "interrupted"
                error: str | None = "工作台关闭，任务中断（不会自动重跑）"
                summary = None
            elif cancel_mode == "cancel":
                status = "cancelled"
                error = "任务已被用户取消"
                summary = None
            elif exit_code == 0:
                status = "succeeded"
                error = None
                summary = build_result_summary(job, out_dir, exit_code=0)
            else:
                status = "failed"
                if exit_code == 3:
                    error = "设计稿违反 design-ir/2.0 契约，发射已阻断（退出码 3）"
                elif exit_code == 2:
                    error = "引擎参数错误（退出码 2）"
                else:
                    error = f"引擎执行失败（退出码 {exit_code}）"
                with write_lock:
                    tail = list(stderr_tail)
                if tail:
                    error += "：" + " | ".join(tail[-4:])
                error = redact_for_output(error)[:1000]
                summary = None
                if (out_dir / "hybrid_report.json").is_file() or (
                    out_dir / "manifest.json"
                ).is_file():
                    try:
                        summary = build_result_summary(job, out_dir, exit_code=exit_code)
                    except Exception:
                        summary = None
            advance_stage("done")
            updated, _event = self.event_log.finish(
                job_id,
                job_dir=job_dir,
                status=status,
                exit_code=exit_code,
                error=error,
                result_summary=summary,
            )
            if updated:
                _write_job_snapshot(job_dir, updated)
        finally:
            if proc is not None and proc.poll() is None:
                terminate_process_tree(int(proc.pid or 0))
            try:
                stdout_file.close()
            except Exception:
                pass
            try:
                stderr_file.close()
            except Exception:
                pass
            self._clear_active()
