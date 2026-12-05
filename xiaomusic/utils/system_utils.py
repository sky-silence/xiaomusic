#!/usr/bin/env python3
"""系统操作和环境相关工具函数"""

import asyncio
import copy
import hashlib
import logging
import os
import platform
import random
import string
import urllib.parse
from http.cookies import SimpleCookie
from urllib.parse import urlparse

import aiohttp
from requests.utils import cookiejar_from_dict

from xiaomusic.utils.security_utils import SENSITIVE_CONFIG_FIELDS, SENSITIVE_MASK

log = logging.getLogger(__package__)
ONLINE_UPDATE_DISABLED_MSG = (
    "出于安全考虑已禁用在线自更新，请通过重新拉取或构建容器镜像升级"
)


def parse_cookie_string_to_dict(cookie_string: str):
    """
    解析 Cookie 字符串
    Args:
        cookie_string: Cookie 字符串
    Returns:
        CookieJar 对象
    """
    cookie = SimpleCookie()
    cookie.load(cookie_string)
    cookies_dict = {k: m.value for k, m in cookie.items()}
    return cookies_dict


def parse_cookie_string(cookie_string: str):
    """
    解析 Cookie 字符串

    Args:
        cookie_string: Cookie 字符串

    Returns:
        CookieJar 对象
    """
    cookies_dict = parse_cookie_string_to_dict(cookie_string)
    return cookiejar_from_dict(cookies_dict, cookiejar=None, overwrite=True)


def validate_proxy(proxy_str: str) -> bool:
    """
    验证代理字符串格式

    Args:
        proxy_str: 代理字符串

    Returns:
        True 如果格式正确

    Raises:
        ValueError: 如果格式不正确
    """
    parsed = urlparse(proxy_str)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Proxy scheme must be http or https")
    if not (parsed.hostname and parsed.port):
        raise ValueError("Proxy hostname and port must be set")

    return True


def get_random(length: int) -> str:
    """
    生成随机字符串

    Args:
        length: 字符串长度

    Returns:
        随机字符串
    """
    return "".join(random.sample(string.ascii_letters + string.digits, length))


def deepcopy_data_no_sensitive_info(data, fields_to_anonymize: list = None):
    """
    深拷贝数据并脱敏

    Args:
        data: 要拷贝的数据（字典或对象）
        fields_to_anonymize: 需要脱敏的字段列表

    Returns:
        脱敏后的深拷贝数据
    """
    if fields_to_anonymize is None:
        fields_to_anonymize = list(SENSITIVE_CONFIG_FIELDS)

    copy_data = copy.deepcopy(data)

    # 检查copy_data是否是字典或具有属性的对象
    if isinstance(copy_data, dict):
        # 对字典进行处理
        for field in fields_to_anonymize:
            if field in copy_data:
                copy_data[field] = SENSITIVE_MASK
    else:
        # 对对象进行处理
        for field in fields_to_anonymize:
            if hasattr(copy_data, field):
                setattr(copy_data, field, SENSITIVE_MASK)

    return copy_data


def try_add_access_control_param(config, url: str) -> str:
    """
    为 URL 添加访问控制参数

    Args:
        config: 配置对象
        url: 原始 URL

    Returns:
        添加了访问控制参数的 URL
    """
    if config.disable_httpauth:
        return url

    url_parts = urllib.parse.urlparse(url)
    file_path = urllib.parse.unquote(url_parts.path)
    correct_code = hashlib.sha256(
        (file_path + config.httpauth_username + config.httpauth_password).encode(
            "utf-8"
        )
    ).hexdigest()
    log.debug(f"rewrite url: [{file_path}, {correct_code}]")

    # make new url
    parsed_get_args = dict(urllib.parse.parse_qsl(url_parts.query))
    parsed_get_args.update({"code": correct_code})
    encoded_get_args = urllib.parse.urlencode(parsed_get_args, doseq=True)
    new_url = urllib.parse.ParseResult(
        url_parts.scheme,
        url_parts.netloc,
        url_parts.path,
        url_parts.params,
        encoded_get_args,
        url_parts.fragment,
    ).geturl()

    return new_url


def is_docker() -> bool:
    """判断是否在 Docker 容器中运行"""
    return os.path.exists("/app/.dockerenv")


def get_os_architecture() -> str:
    """
    获取操作系统架构类型：amd64、arm64、arm-v7

    Returns:
        str: 架构类型
    """
    arch = platform.machine().lower()

    if arch in ("x86_64", "amd64"):
        return "amd64"
    elif arch in ("aarch64", "arm64"):
        return "arm64"
    elif "arm" in arch or "armv7" in arch:
        return "arm-v7"
    else:
        return f"unknown architecture: {arch}"


async def get_latest_version(package_name: str) -> str:
    """
    从 PyPI 获取包的最新版本

    Args:
        package_name: 包名

    Returns:
        最新版本号，失败返回 None
    """
    url = f"https://pypi.org/pypi/{package_name}/json"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status == 200:
                data = await response.json()
                return data["info"]["version"]
            else:
                return None


async def restart_xiaomusic() -> int:
    """
    重启 xiaomusic 程序

    Returns:
        退出码
    """
    # 重启 xiaomusic 程序
    sbp_args = (
        "supervisorctl",
        "restart",
        "xiaomusic",
    )

    cmd = " ".join(sbp_args)
    log.info(f"restart_xiaomusic: {cmd}")
    await asyncio.sleep(2)
    proc = await asyncio.create_subprocess_exec(*sbp_args)
    exit_code = await proc.wait()  # 等待子进程完成
    log.info(f"restart_xiaomusic completed with exit code {exit_code}")
    return exit_code


async def update_version(version: str, lite: bool = True) -> str:
    """已禁用从第三方代理无校验下载覆盖代码的在线自更新能力。"""
    log.warning(
        f"Blocked online self-update request: version={version}, lite={lite}"
    )
    return ONLINE_UPDATE_DISABLED_MSG


async def download_and_extract(url: str, target_directory: str) -> str:
    """已禁用无完整性校验的远程压缩包覆盖解压功能。"""
    log.warning(
        f"Blocked unverified download_and_extract: url={url}, target={target_directory}"
    )
    return ONLINE_UPDATE_DISABLED_MSG
