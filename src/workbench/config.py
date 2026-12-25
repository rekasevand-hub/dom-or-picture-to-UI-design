"""工作台运行配置：环境变量 + 显式参数，默认面向局域网部署。"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path

#: 仓库根目录（src/workbench/config.py -> 上两级）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "output" / "_workbench"
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_QUEUE = 50


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not str(value).strip():
        return default
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def redact_for_output(text: object, *, limit: int | None = None) -> str:
    """统一走 `src.app.utils.redaction`；URL 紧跟中文/英文标点时兜底不崩。"""
    value = str(text if text is not None else "")
    try:
        from src.app.utils.redaction import redact_sensitive_text

        rendered = redact_sensitive_text(value)
    except Exception:
        # 既有 redact_url 对 "http://host:1234)" 这类紧贴标点的 URL 解析端口会抛
        # ValueError；这里仅在失败时隔离标点后重试，避免日志/报错链路被打断。
        softened = re.sub(r"([\)）\]\}，。；、,!?;])", r" \1", value)
        try:
            from src.app.utils.redaction import redact_sensitive_text

            rendered = redact_sensitive_text(softened)
        except Exception:
            rendered = "[REDACTED]"
    if limit is not None and len(rendered) > limit:
        rendered = rendered[: max(0, int(limit) - 3)] + "..."
    return rendered


def exception_for_output(exc: BaseException, *, limit: int = 500) -> str:
    try:
        from src.app.utils.redaction import safe_exception_message

        return safe_exception_message(exc, limit=limit)
    except Exception:
        return redact_for_output(f"{type(exc).__name__}: {exc}", limit=limit)


def _normalize_data_dir(raw: str | Path | None) -> Path:
    if raw is None or not str(raw).strip():
        return DEFAULT_DATA_DIR
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def lan_ipv4_addresses() -> list[str]:
    """尽力探测本机局域网 IPv4（只读 UDP connect，不发包；失败不抛）。"""
    candidates: set[str] = set()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            addr = sock.getsockname()[0]
            if addr:
                candidates.add(str(addr))
        finally:
            sock.close()
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        for addr in socket.gethostbyname_ex(hostname)[2]:
            candidates.add(str(addr))
    except OSError:
        pass
    result: list[str] = []
    for addr in sorted(candidates):
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.version != 4 or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            continue
        result.append(addr)
    return result


@dataclass
class WorkbenchConfig:
    host: str = "0.0.0.0"
    port: int = 8787
    data_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR)
    max_queue: int = DEFAULT_MAX_QUEUE
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    access_token: str | None = None
    allow_local_paths: bool = False
    allow_remote_service_control: bool = False
    figma_bridge_host: str = "127.0.0.1"
    figma_bridge_port: int = 8765
    # v3.1.0 无头交付：默认 plan（落盘 figma_plan.json + prototype.svg，不连 :8765）；
    # 显式设 WORKBENCH_FIGMA_EMITTER=legacy/auto/batch/ws 可回退旧直连桥模式。
    figma_emitter: str = "plan"
    plugin_download_url: str | None = None
    omniparser_url: str = "http://127.0.0.1:8000"
    sse_poll_seconds: float = 0.15
    sse_heartbeat_seconds: float = 15.0
    artifact_poll_seconds: float = 0.8

    @classmethod
    def from_env(cls) -> "WorkbenchConfig":
        token = os.getenv("WORKBENCH_ACCESS_TOKEN")
        if token is not None and not str(token).strip():
            token = None
        return cls(
            host=(os.getenv("WORKBENCH_HOST", "0.0.0.0").strip() or "0.0.0.0"),
            port=_env_int("WORKBENCH_PORT", 8787),
            data_dir=_normalize_data_dir(os.getenv("WORKBENCH_DATA_DIR")),
            max_queue=max(1, _env_int("WORKBENCH_MAX_QUEUE", DEFAULT_MAX_QUEUE)),
            max_upload_bytes=max(
                1, _env_int("WORKBENCH_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES)
            ),
            access_token=token,
            allow_local_paths=_env_bool("WORKBENCH_ALLOW_LOCAL_PATHS", False),
            allow_remote_service_control=_env_bool(
                "WORKBENCH_ALLOW_REMOTE_SERVICE_CONTROL", False
            ),
            figma_bridge_host=(
                os.getenv("WORKBENCH_FIGMA_BRIDGE_HOST", "127.0.0.1").strip()
                or "127.0.0.1"
            ),
            figma_bridge_port=max(
                1, _env_int("WORKBENCH_FIGMA_BRIDGE_PORT", 8765)
            ),
            figma_emitter=(os.getenv("WORKBENCH_FIGMA_EMITTER", "plan").strip().lower() or "plan"),
            plugin_download_url=(os.getenv("WORKBENCH_PLUGIN_DOWNLOAD_URL", "").strip() or None),
            omniparser_url=(
                os.getenv("WORKBENCH_OMNIPARSER_URL", "http://127.0.0.1:8000").rstrip("/")
                or "http://127.0.0.1:8000"
            ),
        )

    def __post_init__(self) -> None:
        self.data_dir = _normalize_data_dir(self.data_dir)
        self.host = str(self.host or "0.0.0.0").strip() or "0.0.0.0"
        self.port = int(self.port)
        self.max_queue = max(1, int(self.max_queue))
        self.max_upload_bytes = max(1, int(self.max_upload_bytes))
        if self.access_token is not None and not str(self.access_token):
            self.access_token = None
        if not self.omniparser_url.startswith(("http://", "https://")):
            self.omniparser_url = "http://127.0.0.1:8000"
        emitter = str(self.figma_emitter or "plan").strip().lower() or "plan"
        if emitter == "ws":
            emitter = "legacy"
        if emitter not in {"plan", "auto", "batch", "legacy"}:
            emitter = "plan"
        self.figma_emitter = emitter
        url = str(self.plugin_download_url or "").strip()
        self.plugin_download_url = url if url.startswith(("http://", "https://")) else None

    # ── 目录布局 ──────────────────────────────────────────────────────────
    @property
    def lock_path(self) -> Path:
        return self.data_dir / "workbench.lock"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "workbench.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def services_dir(self) -> Path:
        return self.data_dir / "services"

    @property
    def feedback_path(self) -> Path:
        return self.data_dir / "feedback.jsonl"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.uploads_dir, self.jobs_dir, self.services_dir):
            path.mkdir(parents=True, exist_ok=True)

    # ── 网络访问信息 ──────────────────────────────────────────────────────
    @property
    def lan_mode(self) -> bool:
        return self.host not in {"127.0.0.1", "localhost", "::1"}

    @property
    def auth_required(self) -> bool:
        return bool(self.access_token)

    @property
    def figma_bridge_url(self) -> str:
        return f"ws://{self.figma_bridge_host}:{self.figma_bridge_port}"

    @property
    def figma_headless(self) -> bool:
        return self.figma_emitter == "plan"

    @property
    def plugin_download_source(self) -> str:
        return "cos" if self.plugin_download_url else "local"

    def advertised_urls(self) -> list[str]:
        """启动横幅 / health 里展示的可访问地址。"""
        urls: list[str] = []
        if self.host in {"127.0.0.1", "localhost", "::1"}:
            urls.append(f"http://127.0.0.1:{self.port}")
            return urls
        if self.host in {"0.0.0.0", "::", ""}:
            urls.append(f"http://127.0.0.1:{self.port}")
            for ip in lan_ipv4_addresses():
                urls.append(f"http://{ip}:{self.port}")
            return urls
        urls.append(f"http://{self.host}:{self.port}")
        return urls
