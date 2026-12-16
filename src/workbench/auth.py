"""可选共享访问口令（Cookie + Bearer）与客户端地址工具。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from typing import Any

SESSION_COOKIE = "workbench_session"
_SESSION_MESSAGE = b"figma-auto-agent-workbench-session-v1"


def token_required(config: Any) -> bool:
    return bool(getattr(config, "access_token", None))


def session_value(token: str) -> str:
    return hmac.new(str(token).encode("utf-8"), _SESSION_MESSAGE, hashlib.sha256).hexdigest()


def verify_token(config: Any, provided: Any) -> bool:
    expected = getattr(config, "access_token", None)
    if not expected:
        return True
    if not isinstance(provided, str) or not provided:
        return False
    return hmac.compare_digest(str(expected), provided)


def is_authenticated(config: Any, request: Any) -> bool:
    token = getattr(config, "access_token", None)
    if not token:
        return True
    provided = ""
    auth_header = request.headers.get("authorization", "") if request is not None else ""
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
        if provided and verify_token(config, provided):
            return True
    cookie = request.cookies.get(SESSION_COOKIE, "") if request is not None else ""
    if cookie and hmac.compare_digest(str(cookie), session_value(str(token))):
        return True
    return False


def client_ip(request: Any) -> str:
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    text = str(host or "").strip()
    if text.lower().startswith("::ffff:"):
        text = text[7:]
    return text


def is_loopback_ip(host: str) -> bool:
    text = str(host or "").strip()
    if text.lower().startswith("::ffff:"):
        text = text[7:]
    if not text:
        return False
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return text.lower() == "localhost"


def hash_client_ip(host: str) -> str:
    text = str(host or "").strip()
    if not text:
        return ""
    digest = hashlib.sha256(f"workbench-ip-v1:{text}".encode("utf-8")).hexdigest()
    return digest[:12]
