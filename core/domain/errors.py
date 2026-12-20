"""CS2 插件领域异常体系与命令执行结果对象。

v2.0 彻底移除以异常作控制流的 ``_CommandFinished`` hack，所有命令服务统一返回
结构化的 :class:`CommandResult`，错误路径使用明确分层的领域异常。
"""

from __future__ import annotations

from dataclasses import dataclass, field


class Cs2Error(Exception):
    """CS2 结果插件所有领域异常的基类。"""

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class FetchError(Cs2Error):
    """远程抓取失败基类。"""

    def __init__(
        self,
        message: str = "",
        *,
        url: str = "",
        status_code: int | None = None,
        code: str | None = "fetch_error",
    ) -> None:
        super().__init__(message, code=code)
        self.url = url
        self.status_code = status_code


class FetchBlockedError(FetchError):
    """上游反爬拦截（如 Cloudflare Turnstile / WAF / 403 / 429 限流）。"""

    def __init__(
        self,
        message: str = "",
        *,
        url: str = "",
        status_code: int | None = None,
        retry_after: float | None = None,
        code: str | None = "fetch_blocked",
    ) -> None:
        super().__init__(message, url=url, status_code=status_code, code=code)
        self.retry_after = retry_after


class FetchTimeoutError(FetchError):
    """页面导航、挑战求解或抓取时间预算超时。"""

    def __init__(
        self,
        message: str = "",
        *,
        url: str = "",
        timeout_seconds: float | None = None,
        code: str | None = "fetch_timeout",
    ) -> None:
        super().__init__(message, url=url, code=code)
        self.timeout_seconds = timeout_seconds


class FetchNetworkError(FetchError):
    """网络传输、DNS、代理、TLS 或非预期 HTTP 响应错误。"""

    def __init__(
        self,
        message: str = "",
        *,
        url: str = "",
        status_code: int | None = None,
        code: str | None = "fetch_network",
    ) -> None:
        super().__init__(message, url=url, status_code=status_code, code=code)


class ParseError(Cs2Error):
    """HLTV HTML / JSON / RSS 结构解析失败。"""

    def __init__(
        self,
        message: str = "",
        *,
        source: str = "",
        code: str | None = "parse_error",
    ) -> None:
        super().__init__(message, code=code)
        self.source = source


class RenderError(Cs2Error):
    """HTML 卡片渲染或图片编码失败。"""

    def __init__(self, message: str = "", *, code: str | None = "render_error") -> None:
        super().__init__(message, code=code)


class ConfigError(Cs2Error):
    """配置校验或运行时配置缺失错误。"""

    def __init__(self, message: str = "", *, code: str | None = "config_error") -> None:
        super().__init__(message, code=code)


class StorageError(Cs2Error):
    """本地持久化（SQLite / 文件缓存）读写失败。"""

    def __init__(self, message: str = "", *, code: str | None = "storage_error") -> None:
        super().__init__(message, code=code)


class UnsupportedSchemaVersionError(StorageError):
    """状态库 schema 版本高于当前插件支持版本，拒绝降级打开。"""

    def __init__(self, message: str = "", *, code: str | None = "unsupported_schema") -> None:
        super().__init__(message, code=code)


@dataclass
class CommandResult:
    """命令与 LLM 工具共享的结构化执行结果（替代 ``_CommandFinished``）。"""

    messages: list[str] = field(default_factory=list)
    images: list[bytes] = field(default_factory=list)
    ok: bool = True
    summary: str = ""
    error_code: str | None = None
    mentions: list[str] = field(default_factory=list)

    @classmethod
    def text(
        cls,
        message: str,
        *,
        summary: str = "",
        mentions: list[str] | None = None,
    ) -> CommandResult:
        """构造纯文本成功响应。"""
        return cls(
            messages=[message],
            images=[],
            ok=True,
            summary=summary or message,
            mentions=list(mentions or ()),
        )

    @classmethod
    def image(
        cls,
        png: bytes,
        *,
        caption: str = "",
        summary: str = "",
        mentions: list[str] | None = None,
    ) -> CommandResult:
        """构造图片卡片成功响应（可选附带文案与 @ 列表）。"""
        return cls(
            messages=[caption] if caption else [],
            images=[png],
            ok=True,
            summary=summary or caption,
            mentions=list(mentions or ()),
        )

    @classmethod
    def error(
        cls,
        message: str,
        *,
        error_code: str | None = "command_error",
        summary: str = "",
    ) -> CommandResult:
        """构造失败响应。"""
        return cls(
            messages=[message],
            images=[],
            ok=False,
            summary=summary or message,
            error_code=error_code,
        )


__all__ = [
    "CommandResult",
    "ConfigError",
    "Cs2Error",
    "FetchBlockedError",
    "FetchError",
    "FetchNetworkError",
    "FetchTimeoutError",
    "ParseError",
    "RenderError",
    "StorageError",
    "UnsupportedSchemaVersionError",
]
