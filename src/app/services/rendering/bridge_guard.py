# -*- coding: utf-8 -*-
"""Figma 桥接进程守护：连接被拒时自动拉起 `bridge_server` 并等插件重连。

`WinError 10061`（连接被拒）在 v1.8 实测里出现过多次：桥接服务被手工重启、被
OOM 杀掉、或上一个任务 `taskkill` 之后忘了拉起来，发射端就直接整页失败。

这里只做一件事：**端口不通就后台拉起服务，再等 5~8 秒**。不碰任何重建/绘制逻辑。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

#: 等插件自动重连的上限（实测断开后 1~2s 就会重连）
DEFAULT_WAIT_SECONDS = 8.0
#: 轮询间隔
POLL_SECONDS = 0.4
#: 项目根（`src/` 的上一级），拉起子进程时要作为 cwd
PROJECT_ROOT = Path(__file__).resolve().parents[4]


def parse_endpoint(url: str) -> tuple[str, int]:
    """`ws://127.0.0.1:8765/command` → `("127.0.0.1", 8765)`。"""
    parsed = urlparse(str(url or ""))
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 8765)
    return host, port


def port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _spawn_server(log_path: Path | None = None) -> subprocess.Popen | None:
    """后台拉起桥接服务；Windows 上脱离父进程的控制台，避免任务结束把它带走。"""
    log = log_path or (PROJECT_ROOT / "output" / "_bridge_guard.log")
    log.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    kwargs: dict = {
        "cwd": str(PROJECT_ROOT),
        "env": env,
        "stdout": log.open("ab"),
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：父进程退出后服务继续活着
        kwargs["creationflags"] = 0x00000008 | 0x00000200
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "src.app.services.bridge_server"], **kwargs
        )
    except Exception:  # noqa: BLE001 - 拉不起来就上报不可用，不抛
        return None


def ensure_bridge_running(
    url: str,
    *,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    spawn: bool = True,
    log_path: Path | None = None,
) -> dict:
    """确保桥接端口可用。返回 `{available, spawned, waited_seconds, host, port}`。"""
    host, port = parse_endpoint(url)
    started = time.time()
    if port_open(host, port):
        return {
            "available": True,
            "spawned": False,
            "waited_seconds": 0.0,
            "host": host,
            "port": port,
        }
    spawned = False
    if spawn:
        spawned = _spawn_server(log_path) is not None
    deadline = started + max(0.0, float(wait_seconds))
    while time.time() < deadline:
        if port_open(host, port):
            return {
                "available": True,
                "spawned": spawned,
                "waited_seconds": round(time.time() - started, 2),
                "host": host,
                "port": port,
            }
        time.sleep(POLL_SECONDS)
    return {
        "available": port_open(host, port),
        "spawned": spawned,
        "waited_seconds": round(time.time() - started, 2),
        "host": host,
        "port": port,
    }
