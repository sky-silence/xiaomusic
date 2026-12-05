"""安全校验与脱敏工具模块。

提供 SSRF 目标地址校验、内部 plugin-url 安全解析、
插件路径穿越校验、上传文件名校验以及敏感配置脱敏工具。
"""

import asyncio
import base64
import ipaddress
import json
import os
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from urllib.parse import ParseResult, parse_qs, urlparse

from xiaomusic.utils.file_utils import safe_join_path

ALLOWED_PROXY_SCHEMES = ("http", "https")
SELF_PROXY_SCHEME = "self"
SELF_PLUGIN_URL_PATH = "/api/proxy/plugin-url"
DEFAULT_HTTP_PORT = 80
DEFAULT_HTTPS_PORT = 443
BASE64_BLOCK_SIZE = 4
MAX_PLUGIN_NAME_LENGTH = 100
MAX_JS_PLUGIN_SIZE_BYTES = 2 * 1024 * 1024
JS_PLUGIN_EXTENSION = ".js"
SENSITIVE_MASK = "******"
SENSITIVE_CONFIG_FIELDS = (
    "account",
    "password",
    "cookie",
    "httpauth_username",
    "httpauth_password",
)
MASKED_RESPONSE_FIELDS = ("password", "httpauth_password", "cookie")
RESERVED_PLUGIN_NAMES = frozenset({"ALL", "all", "OpenAPI", "OPENAPI"})
FORBIDDEN_FILENAME_CHARS = ("/", "\\", "\x00")
CONTROL_CHAR_PATTERN = re.compile(r"[\r\n\x00]")
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "::"})

AsyncResolver = Callable[[str, int], Awaitable[list[str]]]
SyncResolver = Callable[[str, int], list[str]]


def normalize_netloc(hostname: str, port: int | None, scheme: str) -> str:
    """将主机名与端口标准化为 host:port 形式，便于比较。"""
    normalized_host = hostname.strip().lower().strip("[]")
    if port is None:
        port = DEFAULT_HTTPS_PORT if scheme == "https" else DEFAULT_HTTP_PORT
    if ":" in normalized_host:
        return f"[{normalized_host}]:{port}"
    return f"{normalized_host}:{port}"


def build_self_netlocs(config) -> set[str]:
    """构建服务自身监听地址集合，防止代理回环访问自身管理接口。"""
    netlocs: set[str] = set()
    ports = {int(config.port), int(config.public_port)}
    hosts = set(LOOPBACK_HOSTS)
    parsed_host = urlparse(config.hostname or "")
    if parsed_host.hostname:
        hosts.add(parsed_host.hostname.lower())

    for host in hosts:
        for port in ports:
            netlocs.add(normalize_netloc(host, port, "http"))
    return netlocs


def is_disallowed_ip(ip_str: str, allow_private: bool = False) -> bool:
    """判断 IP 是否属于代理禁止访问的地址范围。"""
    ip_obj = ipaddress.ip_address(ip_str.strip())
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped

    # 无论是否允许内网，始终拦截链路本地(云元数据)、未指定、多播和保留地址
    if (
        ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    ):
        return True

    if allow_private:
        return False

    return ip_obj.is_loopback or ip_obj.is_private or (not ip_obj.is_global)


def _validate_url_syntax(url: str) -> ParseResult:
    """校验外部 URL 的基础语法与协议白名单。"""
    if not url or not isinstance(url, str):
        raise ValueError("URL 不能为空")
    if CONTROL_CHAR_PATTERN.search(url):
        raise ValueError("URL 包含非法控制字符")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"不支持的 URL 协议: {parsed.scheme}")
    if not parsed.hostname:
        raise ValueError("URL 缺少有效主机名")
    return parsed


def _check_resolved_ips(
    parsed: ParseResult,
    resolved_ips: list[str],
    self_netlocs: set[str] | None,
    allowed_private_netlocs: set[str] | None,
    allow_private: bool,
) -> ParseResult:
    """校验主机名与解析后的 IP 列表是否满足 SSRF 防护策略。"""
    scheme = parsed.scheme.lower()
    target_netloc = normalize_netloc(parsed.hostname or "", parsed.port, scheme)
    if self_netlocs and target_netloc in self_netlocs:
        raise ValueError("禁止代理访问服务自身地址")

    if not resolved_ips:
        raise ValueError("无法解析目标主机地址")

    effective_allow_private = allow_private or (
        bool(allowed_private_netlocs) and target_netloc in allowed_private_netlocs
    )
    for ip_str in resolved_ips:
        if is_disallowed_ip(ip_str, allow_private=effective_allow_private):
            raise ValueError(f"禁止代理访问受限地址: {ip_str}")
    return parsed


async def _default_async_resolve(hostname: str, port: int) -> list[str]:
    """使用系统解析器异步解析主机名对应的全部 IP 地址。"""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return list({info[4][0] for info in infos if info and info[4]})


def _default_sync_resolve(hostname: str, port: int) -> list[str]:
    """使用系统解析器同步解析主机名对应的全部 IP 地址。"""
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return list({info[4][0] for info in infos if info and info[4]})


async def validate_proxy_url(
    url: str,
    *,
    self_netlocs: set[str] | None = None,
    allowed_private_netlocs: set[str] | None = None,
    allow_private: bool = False,
    resolver: AsyncResolver | None = None,
) -> ParseResult:
    """异步校验代理目标 URL，防止 SSRF 与访问服务自身。"""
    parsed = _validate_url_syntax(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (
        DEFAULT_HTTPS_PORT if scheme == "https" else DEFAULT_HTTP_PORT
    )
    resolve_fn = resolver or _default_async_resolve
    try:
        resolved_ips = await resolve_fn(parsed.hostname or "", port)
    except OSError as exc:
        raise ValueError(f"目标主机解析失败: {exc}") from exc

    return _check_resolved_ips(
        parsed,
        resolved_ips,
        self_netlocs=self_netlocs,
        allowed_private_netlocs=allowed_private_netlocs,
        allow_private=allow_private,
    )


def validate_external_url_sync(
    url: str,
    *,
    self_netlocs: set[str] | None = None,
    allowed_private_netlocs: set[str] | None = None,
    allow_private: bool = False,
    resolver: SyncResolver | None = None,
) -> ParseResult:
    """同步校验外部下载 URL（供 requests 同步调用场景使用）。"""
    parsed = _validate_url_syntax(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (
        DEFAULT_HTTPS_PORT if scheme == "https" else DEFAULT_HTTP_PORT
    )
    resolve_fn = resolver or _default_sync_resolve
    try:
        resolved_ips = resolve_fn(parsed.hostname or "", port)
    except OSError as exc:
        raise ValueError(f"目标主机解析失败: {exc}") from exc

    return _check_resolved_ips(
        parsed,
        resolved_ips,
        self_netlocs=self_netlocs,
        allowed_private_netlocs=allowed_private_netlocs,
        allow_private=allow_private,
    )


def parse_self_plugin_url(url: str) -> dict:
    """仅允许解析白名单内的 self:///api/proxy/plugin-url?data=... 地址。"""
    parsed = urlparse(url)
    if (
        parsed.scheme != SELF_PROXY_SCHEME
        or parsed.netloc != ""
        or parsed.path != SELF_PLUGIN_URL_PATH
    ):
        raise ValueError("不支持的内部代理地址")

    data_values = parse_qs(parsed.query).get("data")
    if not data_values or not data_values[0]:
        raise ValueError("内部插件代理地址缺少 data 参数")

    encoded = data_values[0].replace(" ", "+")
    missing_padding = len(encoded) % BASE64_BLOCK_SIZE
    if missing_padding:
        encoded += "=" * (BASE64_BLOCK_SIZE - missing_padding)

    try:
        payload = json.loads(base64.b64decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise ValueError("内部插件代理参数解码失败") from exc

    if not isinstance(payload, dict):
        raise ValueError("内部插件代理参数必须为 JSON 对象")
    return payload


def validate_plugin_name(plugin_name: str) -> str:
    """校验 JS 插件名称，防止保留名冲突和路径穿越攻击。"""
    if not plugin_name or not isinstance(plugin_name, str):
        raise ValueError("插件名称不能为空")
    if plugin_name != plugin_name.strip() or len(plugin_name) > MAX_PLUGIN_NAME_LENGTH:
        raise ValueError("插件名称长度或首尾空白不合法")
    if plugin_name in RESERVED_PLUGIN_NAMES:
        raise ValueError(f"插件名非法，不能命名为保留字: {plugin_name}")
    if any(ch in plugin_name for ch in FORBIDDEN_FILENAME_CHARS):
        raise ValueError("插件名称包含非法路径字符")
    if ".." in plugin_name or plugin_name.startswith("."):
        raise ValueError("插件名称不允许包含相对路径段")
    if os.path.basename(plugin_name) != plugin_name:
        raise ValueError("插件名称必须为单级文件名")
    return plugin_name


def resolve_safe_plugin_path(plugins_dir: str, plugin_name: str) -> str:
    """解析并校验 JS 插件文件路径，确保结果严格位于插件目录内。"""
    safe_name = validate_plugin_name(plugin_name)
    filename = f"{safe_name}{JS_PLUGIN_EXTENSION}"
    return safe_join_path(plugins_dir, filename)


def validate_upload_music_filename(
    filename: str, allowed_extensions: Iterable[str]
) -> str:
    """校验上传音乐文件名与扩展名，防止路径穿越和任意文件上传。"""
    if not filename or not isinstance(filename, str):
        raise ValueError("文件名不能为空")
    if any(ch in filename for ch in FORBIDDEN_FILENAME_CHARS) or ".." in filename:
        raise ValueError("文件名包含非法路径字符")
    if os.path.basename(filename) != filename or filename.startswith("."):
        raise ValueError("文件名不合法")

    _, ext = os.path.splitext(filename)
    allowed_set = {item.lower() for item in allowed_extensions}
    if ext.lower() not in allowed_set:
        raise ValueError(f"不支持的音频文件类型: {ext or '(无扩展名)'}")
    return filename


def mask_sensitive_config_dict(data: dict) -> dict:
    """对返回前端的配置字典中敏感字段进行脱敏处理。"""
    masked = dict(data)
    for field in MASKED_RESPONSE_FIELDS:
        if field == "cookie":
            masked[field] = SENSITIVE_MASK if masked.get(field) else ""
        else:
            masked[field] = SENSITIVE_MASK
    return masked


def restore_masked_config_fields(incoming: dict, current_config) -> dict:
    """在保存配置时还原未修改的脱敏占位字段，避免覆盖原敏感凭据。"""
    restored = dict(incoming)
    for field in ("password", "httpauth_password"):
        if field in restored and (
            restored[field] == SENSITIVE_MASK or restored[field] == ""
        ):
            restored[field] = getattr(current_config, field, "")
    if "cookie" in restored and restored["cookie"] == SENSITIVE_MASK:
        restored["cookie"] = getattr(current_config, "cookie", "")
    return restored
