"""`python -m src.workbench` / `figma-workbench` 启动入口（默认 0.0.0.0:8787 局域网访问）。"""

from __future__ import annotations

import argparse
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import __version__
from .app import create_app
from .config import PROJECT_ROOT, WorkbenchConfig, _normalize_data_dir

BRIDGE_MODULE = "src.app.services.bridge_server"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="figma-workbench",
        description="Figma Auto Agent v3.1 局域网 Web 工作台（单车道异步任务队列 + 卷帘验收台 + Figma 无头计划包）",
    )
    parser.add_argument("--host", default=None, help="监听地址（默认读 WORKBENCH_HOST 或 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认读 WORKBENCH_PORT 或 8787）")
    parser.add_argument(
        "--data-dir", default=None, help="数据目录（默认读 WORKBENCH_DATA_DIR 或 output/_workbench）"
    )
    parser.add_argument(
        "--with-bridge",
        action="store_true",
        help="旧版直连桥模式按需启用：启动前检测 Figma Bridge :8765，未监听时一并拉起并在退出时回收自启子进程（v3.1 默认无头不需要）",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="服务就绪后自动打开本机浏览器（http://127.0.0.1:<port>）",
    )
    return parser


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def config_from_args(args: argparse.Namespace) -> WorkbenchConfig:
    """CLI 优先于环境变量，环境变量优先于默认值。"""
    config = WorkbenchConfig.from_env()
    if getattr(args, "host", None) is not None:
        config.host = str(args.host)
    if getattr(args, "port", None) is not None:
        config.port = int(args.port)
    if getattr(args, "data_dir", None) is not None:
        config.data_dir = _normalize_data_dir(args.data_dir)
    return config


def detect_cv2_warning() -> str | None:
    """检测 cv2 >= 5.0（系统 Python 3.13 已知坑），返回中文警告文本。"""
    try:
        import cv2  # type: ignore

        version_text = str(getattr(cv2, "__version__", "") or "")
    except Exception:
        return None
    try:
        major = int(version_text.split(".")[0])
    except (ValueError, IndexError):
        return None
    if major >= 5:
        return (
            f"[workbench][警告] 检测到 cv2 {version_text}（>= 5.0）：系统 Python 3.13 上 "
            "HoughLinesP 返回形状变化会导致感知链路异常。\n"
            "  请切换到 omni Conda 环境启动：\n"
            "    C:/Users/lzq/.conda/envs/omni/python.exe -m src.workbench\n"
            "    或运行 scripts/start_workbench.bat（自动定位 omni 解释器）"
        )
    return None


def check_interpreter_guard(stream=None) -> bool:
    """打印严重警告但不阻断启动（返回 True 表示命中了高风险 cv2 版本）。"""
    out = stream or sys.stdout
    warning = detect_cv2_warning()
    if warning:
        print(warning, file=out, flush=True)
        return True
    return False


def is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_port(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_port_open(host, port, timeout=0.25):
            return True
        time.sleep(0.1)
    return False


def ensure_bridge_running(config: WorkbenchConfig) -> tuple[subprocess.Popen | None, Path | None]:
    """端口未监听时拉起 Figma Bridge 子进程；返回 (进程或 None, 日志路径或 None)。"""
    host = config.figma_bridge_host or "127.0.0.1"
    port = int(config.figma_bridge_port)
    if is_port_open(host, port):
        return None, None
    config.services_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.services_dir / "figma_bridge.log"
    with log_path.open("ab") as log_handle:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", BRIDGE_MODULE],
            cwd=str(PROJECT_ROOT),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    wait_for_port(host, port, timeout=5.0)
    return proc, log_path


def stop_owned_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
    except Exception:
        pass


def open_browser_when_ready(url: str, host: str, port: int, timeout: float = 30.0) -> threading.Thread:
    connect_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host

    def _worker() -> None:
        if wait_for_port(connect_host, int(port), timeout=timeout):
            try:
                webbrowser.open(url)
            except Exception:
                pass

    thread = threading.Thread(target=_worker, name="workbench-open-browser", daemon=True)
    thread.start()
    return thread


def format_banner(
    config: WorkbenchConfig,
    *,
    bridge_state: str = "",
    version: str | None = None,
) -> str:
    ver = version or __version__
    lines = [
        "=" * 68,
        f"  Figma Auto Agent · UI Workbench  v{ver}",
        "=" * 68,
        f"  数据目录       : {config.data_dir}",
        f"  本机访问       : http://127.0.0.1:{config.port}",
    ]
    lan_urls = [url for url in config.advertised_urls() if "127.0.0.1" not in url]
    if config.host in {"0.0.0.0", "::", ""}:
        if lan_urls:
            for index, url in enumerate(lan_urls):
                label = "局域网分享     " if index == 0 else "               "
                lines.append(f"  {label}: {url}")
        else:
            lines.append("  局域网分享     : 未探测到可用局域网 IP（仍可本机访问）")
    elif lan_urls:
        lines.append(f"  监听地址       : {lan_urls[0]}")
    lines.append(
        f"  Windows 防火墙 : 局域网其他电脑打不开时，请以管理员身份放行 TCP {config.port}："
    )
    lines.append(
        f'                   netsh advfirewall firewall add rule name="Figma Workbench" '
        f"dir=in action=allow protocol=TCP localport={config.port}"
    )
    lines.append(
        "  Figma 路线     : 默认无头交付（figma_plan.json 导入包 + prototype.svg 零插件兜底），"
        "不依赖 :8765"
    )
    lines.append(
        "                   本地 Figma Desktop 导入插件后拖入计划包 1~2 秒出画板；"
        "旧直连桥模式可加 --with-bridge 按需启用"
    )
    if config.auth_required:
        lines.append("  访问口令       : 已启用（Cookie / Bearer）")
    else:
        lines.append("  访问口令       : 未启用（同一局域网内免密访问；可设 WORKBENCH_ACCESS_TOKEN 开启）")
    if bridge_state:
        lines.append(f"  Figma Bridge   : {bridge_state}")
    lines.append("=" * 68)
    return "\n".join(lines)


def _make_server(app, config: WorkbenchConfig):
    import uvicorn

    class _SignalServer(uvicorn.Server):
        def install_signal_handlers(self) -> None:
            def _handle(signum, frame) -> None:  # noqa: ANN001
                self.should_exit = True

            for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
                if sig is None:
                    continue
                try:
                    signal.signal(sig, _handle)
                except (ValueError, OSError):
                    pass

    uvi_config = uvicorn.Config(app, host=config.host, port=config.port, log_level="info")
    return _SignalServer(uvi_config)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.port is not None and not (1 <= int(args.port) <= 65535):
        print("[workbench][错误] --port 必须在 1~65535 之间", file=sys.stderr)
        return 2
    # --help 在 parse_args 阶段即返回 0；守卫只在实际启动时执行。
    check_interpreter_guard()

    config = config_from_args(args)
    config.ensure_dirs()

    bridge_proc: subprocess.Popen | None = None
    bridge_state = ""
    if args.with_bridge:
        host = config.figma_bridge_host
        port = int(config.figma_bridge_port)
        if is_port_open(host, port):
            bridge_state = f":{port} 已在线（复用现有进程）"
        else:
            try:
                bridge_proc, log_path = ensure_bridge_running(config)
                if bridge_proc is not None and bridge_proc.poll() is None:
                    bridge_state = (
                        f"已自启 :{port}（PID {bridge_proc.pid} · 日志 {log_path} · 退出时自动回收）"
                    )
                else:
                    bridge_state = (
                        f":{port} 拉起失败（请手动启动或查看 {config.services_dir / 'figma_bridge.log'}）"
                    )
            except Exception as exc:  # noqa: BLE001
                bridge_state = f"拉起失败: {type(exc).__name__}: {exc}"

    try:
        print(format_banner(config, bridge_state=bridge_state), flush=True)
        if args.open_browser:
            open_browser_when_ready(
                f"http://127.0.0.1:{config.port}", config.host, config.port
            )
        app = create_app(config)
        server = _make_server(app, config)
        server.run()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if bridge_proc is not None:
            stop_owned_process(bridge_proc)
            print("[workbench] 已回收本次自启的 Figma Bridge 子进程", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
