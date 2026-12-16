"""前置依赖探测（Figma Bridge / OmniParser / LLM Key）与宿主机专享拉起。"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, WorkbenchConfig

try:  # websockets 已在运行期依赖内；缺失时降级为仅 TCP 探测
    from websockets.sync.client import connect as ws_sync_connect
except Exception:  # pragma: no cover - 环境兜底
    ws_sync_connect = None  # type: ignore[assignment]

SERVICE_SPECS: dict[str, dict[str, str]] = {
    "figma_bridge": {"module": "src.app.services.bridge_server"},
    "omniparser": {"module": "src.app.services.omniparser.omniparser_server"},
}


class ServiceStartError(RuntimeError):
    """后台拉起前置服务失败。"""


def _tcp_reachable(host: str, port: int, timeout: float = 0.4) -> tuple[bool, str | None]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, None
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def probe_figma_bridge(config: WorkbenchConfig) -> dict[str, Any]:
    host = config.figma_bridge_host
    port = int(config.figma_bridge_port)
    url = f"ws://{host}:{port}"
    reachable, tcp_error = _tcp_reachable(host, port)
    result: dict[str, Any] = {
        "name": "figma_bridge",
        "ok": False,
        "reachable": reachable,
        "ws_ok": False,
        "plugin_connected": None,
        "host": host,
        "port": port,
        "url": url,
        "error": tcp_error,
    }
    if not reachable:
        return result
    if ws_sync_connect is None:
        result.update(ok=True, error=None)
        return result
    try:
        connection = ws_sync_connect(
            f"{url}/command",
            open_timeout=0.6,
            close_timeout=0.2,
            max_size=1 << 20,
            proxy=None,
        )
        try:
            connection.close()
        except Exception:
            pass
        result.update(ok=True, ws_ok=True, error=None)
    except Exception as exc:  # noqa: BLE001 - 探测失败只记原因
        result["ws_error"] = f"{type(exc).__name__}: {exc}"
    return result


def probe_omniparser(config: WorkbenchConfig) -> dict[str, Any]:
    url = config.omniparser_url.rstrip("/")
    result: dict[str, Any] = {
        "name": "omniparser",
        "ok": False,
        "ready": False,
        "reachable": False,
        "status": None,
        "model_loaded": False,
        "url": url,
        "error": None,
    }
    try:
        import httpx

        with httpx.Client(timeout=0.8, trust_env=False) as client:
            response = client.get(f"{url}/health")
        result["reachable"] = True
        if response.status_code != 200:
            result["error"] = f"HTTP {response.status_code}"
            return result
        try:
            body = response.json()
        except ValueError:
            body = {}
        status_value = str(body.get("status") or "")
        model_loaded = bool(body.get("model_loaded"))
        result.update(
            status=status_value,
            model_loaded=model_loaded,
            ok=status_value == "ok",
            ready=status_value == "ok" and model_loaded,
        )
        if status_value != "ok":
            result["error"] = "status != ok"
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def _dotenv_has_key(name: str, env_path: Path | None = None) -> bool:
    path = env_path or (PROJECT_ROOT / ".env")
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return bool(value.strip().strip('"').strip("'"))
    return False


def probe_llm_key(config: WorkbenchConfig, env_name: str = "VISION_API_KEY") -> dict[str, Any]:
    present = bool(str(os.getenv(env_name) or "").strip()) or _dotenv_has_key(env_name)
    return {
        "name": "llm_key",
        "ok": present,
        "present": present,
        "env": env_name,
        "error": None if present else f"{env_name} 未配置",
    }


def probe_all(config: WorkbenchConfig) -> dict[str, Any]:
    """并发探测三项依赖，避免健康检查串行等待超时。"""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as pool:
        figma_future = pool.submit(probe_figma_bridge, config)
        omni_future = pool.submit(probe_omniparser, config)
        key_future = pool.submit(probe_llm_key, config)
        return {
            "figma_bridge": figma_future.result(),
            "omniparser": omni_future.result(),
            "llm_key": key_future.result(),
        }


class ServiceManager:
    """管理由工作台自己拉起的前置服务子进程（退出时只回收自己拉起的）。"""

    def __init__(self, config: WorkbenchConfig) -> None:
        self.config = config
        self._managed: dict[str, subprocess.Popen[Any]] = {}
        self._lock = threading.Lock()
        self.popen_factory = subprocess.Popen

    def _probe(self, name: str) -> dict[str, Any]:
        if name == "figma_bridge":
            return probe_figma_bridge(self.config)
        if name == "omniparser":
            return probe_omniparser(self.config)
        raise KeyError(name)

    def _is_alive(self, proc: subprocess.Popen[Any]) -> bool:
        return proc.poll() is None

    def start(self, name: str) -> dict[str, Any]:
        if name not in SERVICE_SPECS:
            raise KeyError(name)
        with self._lock:
            probe = self._probe(name)
            ready = bool(
                probe.get("ok")
                if name == "figma_bridge"
                else (probe.get("ok") and probe.get("model_loaded"))
            )
            if ready or (name == "omniparser" and probe.get("ok")):
                return {
                    "name": name,
                    "started": False,
                    "already_running": True,
                    "pid": None,
                    "log_file": f"services/{name}.log",
                    "ready": ready,
                    "probe": probe,
                }
            existing = self._managed.get(name)
            if existing is not None and self._is_alive(existing):
                return {
                    "name": name,
                    "started": False,
                    "already_running": True,
                    "pid": existing.pid,
                    "log_file": f"services/{name}.log",
                    "ready": ready,
                    "probe": probe,
                }
            self.config.ensure_dirs()
            log_path = self.config.services_dir / f"{name}.log"
            module = SERVICE_SPECS[name]["module"]
            cmd = [sys.executable, "-u", "-m", module]
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            creationflags = 0
            if os.name == "nt":
                creationflags = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            try:
                with log_path.open("ab") as log_handle:
                    proc = self.popen_factory(
                        cmd,
                        cwd=str(PROJECT_ROOT),
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        env=env,
                        creationflags=creationflags,
                    )
            except OSError as exc:
                raise ServiceStartError(
                    f"无法启动 {name} 服务进程：{type(exc).__name__}: {exc}"
                ) from exc
            self._managed[name] = proc
        deadline = time.time() + 1.0
        latest_probe = probe
        while time.time() < deadline:
            if proc.poll() is not None:
                self._managed.pop(name, None)
                raise ServiceStartError(
                    f"{name} 服务进程提前退出（退出码 {proc.returncode}），"
                    f"请查看 services/{name}.log"
                )
            time.sleep(0.1)
            latest_probe = self._probe(name)
            if name == "figma_bridge" and latest_probe.get("ok"):
                break
            if name == "omniparser" and latest_probe.get("ok"):
                break
        ready = bool(
            latest_probe.get("ok")
            if name == "figma_bridge"
            else (latest_probe.get("ok") and latest_probe.get("model_loaded"))
        )
        return {
            "name": name,
            "started": True,
            "already_running": False,
            "pid": proc.pid,
            "log_file": f"services/{name}.log",
            "ready": ready,
            "probe": latest_probe,
        }

    def managed_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            snapshot: dict[str, dict[str, Any]] = {}
            for name, proc in list(self._managed.items()):
                snapshot[name] = {
                    "pid": proc.pid,
                    "alive": proc.poll() is None,
                    "log_file": f"services/{name}.log",
                }
            return snapshot

    def shutdown(self) -> None:
        with self._lock:
            items = list(self._managed.items())
            self._managed.clear()
        for _name, proc in items:
            if proc.poll() is not None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
