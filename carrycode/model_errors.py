"""模型请求错误及 Anthropic 错误响应的解析。"""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError


class ModelRequestError(RuntimeError):
    """保留请求失败的诊断信息，供调用方决定如何恢复。"""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        request_id: str | None = None,
        headers: dict[str, str] | None = None,
        cause_type: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.error_code = error_code
        self.request_id = request_id
        self.headers = headers or {}
        self.cause_type = cause_type
        self.detail = detail or message


def from_http_error(error: HTTPError) -> ModelRequestError:
    raw = error.read().decode("utf-8", "replace") if error.fp else ""
    try:
        payload: Any = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    inner = payload.get("error")
    details = inner.get("details") if isinstance(inner, dict) else None
    message = inner.get("message") if isinstance(inner, dict) else inner
    if not isinstance(message, str) or not message:
        message = raw.strip()[:300] or "(no body)"
    error_type = inner.get("type") if isinstance(inner, dict) else None
    error_code = details.get("error_code") if isinstance(details, dict) else None
    headers = {
        name.lower(): value
        for name, value in (error.headers.items() if error.headers else [])
        if name.lower() in {"retry-after", "x-should-retry", "request-id", "x-request-id"}
        or name.lower().startswith("anthropic-ratelimit-")
    }
    request_id = payload.get("request_id") or headers.get("request-id") or headers.get("x-request-id")
    display = f"HTTP {error.code}：{message}"
    if isinstance(request_id, str) and request_id:
        display += f"（请求 ID：{request_id}）"
    return ModelRequestError(
        display,
        status=error.code,
        error_type=error_type if isinstance(error_type, str) else None,
        error_code=error_code if isinstance(error_code, str) else None,
        request_id=request_id if isinstance(request_id, str) else None,
        headers=headers,
        detail=message,
    )


def is_context_overflow(error: ModelRequestError) -> bool:
    return error.status == 400 and "prompt is too long" in error.detail.lower()
