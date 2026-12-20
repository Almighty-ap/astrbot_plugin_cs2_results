"""输入边界校验与日志脱敏工具。

所有会进入抓取器（curl_cffi / Camoufox / Playwright）的用户输入必须先在这里收敛成
受信 URL；抓取器本身还会做第二层 host/redirect 校验，形成纵深防御。
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

HLTV_BASE = "https://www.hltv.org"
_HLTV_ALLOWED_HOSTS = frozenset({"www.hltv.org", "hltv.org"})

# 合法 HLTV 比赛 ID：1~15 位正整数（拒绝 "0"、全零或前导零 ID 及超长异常 ID）
_MATCH_ID_RE = re.compile(r"^[1-9][0-9]{0,14}$", re.ASCII)
_MATCH_PATH_RE = re.compile(
    r"^/matches/(?P<id>[1-9][0-9]{0,14})(?:/(?P<slug>[^/?#]+))?/?$",
    re.ASCII,
)
# 严格 24 小时制 HH:MM（00:00 ~ 23:59）
_HHMM_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$", re.ASCII)
# 匹配 URL 中的 userinfo@ 凭据段（不跨空白、路径分隔、引号、括号或另一处 scheme://）
_URL_CRED_RE = re.compile(
    r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)(?:(?!://)[^\s/?#'\"<>()\[\]])+@"
)
_FORBIDDEN_PATH_TOKENS = ("%2e", "%2f", "%5c", "\\")


def _has_traversal(path: str) -> bool:
    """检查 URL 路径中是否包含编码或明文的路径穿越片段（`.`, `..`, `%2e`, `%2f`, `%5c`, `\\`）。"""
    lowered = path.lower()
    if any(token in lowered for token in _FORBIDDEN_PATH_TOKENS):
        return True

    decoded = path
    for _ in range(2):
        prev = decoded
        decoded = unquote(decoded)
        decoded_lower = decoded.lower()
        if any(token in decoded_lower for token in _FORBIDDEN_PATH_TOKENS):
            return True
        for seg in decoded.split("/"):
            if seg in (".", ".."):
                return True
        if decoded == prev:
            break

    return any(seg in (".", "..") for seg in path.split("/"))


def hltv_match_url(value: str) -> str | None:
    """把比赛 ID 或 HLTV 比赛 URL 规范化为 ``https://www.hltv.org/...``；非法输入返回 None。"""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or not raw.isascii():
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return None

    # 纯数字快捷输入：HLTV match_id
    if raw.isdigit():
        if not _MATCH_ID_RE.fullmatch(raw):
            return None
        return f"{HLTV_BASE}/matches/{raw}/x"

    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None

    if parsed.scheme != "https":
        return None
    if parsed.hostname not in _HLTV_ALLOWED_HOSTS:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if port not in (None, 443):
        return None

    path = parsed.path
    if _has_traversal(path):
        return None
    if not _MATCH_PATH_RE.fullmatch(path):
        return None

    return urlunsplit(("https", "www.hltv.org", path, "", ""))


def validate_hhmm(value: str) -> tuple[int, int] | None:
    """严格校验 24 小时制 ``HH:MM``（``00:00``~``23:59``），合法返回 ``(hour, minute)``。"""
    if not isinstance(value, str):
        return None
    match = _HHMM_RE.fullmatch(value.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def redact_proxy_url(text: str) -> str:
    """剥离文本或日志中任意 URL 的 ``user:pass@`` 认证信息，保留协议与主机端口。"""
    if not text:
        return ""
    return _URL_CRED_RE.sub(r"\1", str(text))


__all__ = [
    "HLTV_BASE",
    "hltv_match_url",
    "redact_proxy_url",
    "validate_hhmm",
]
