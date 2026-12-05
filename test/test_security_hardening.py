"""安全加固核心回归测试套件。

覆盖以下三大安全修复项的全部 public 方法与关键边界：
1. API 鉴权补齐、/proxy 防 SSRF 与认证绕过、敏感配置（含 cookie）脱敏；
2. JS 插件默认关闭、Node.js 权限隔离、VM 沙箱加固与防路径穿越；
3. 移除 Sentry/GA4/Umami 遥测外联与禁用无校验在线自更新。
"""

import ast
import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from xiaomusic.analytics import Analytics
from xiaomusic.js_plugin_manager import (
    JS_PLUGIN_DISABLED_ERROR,
    NODE_PERMISSION_FLAG,
    JSPluginManager,
)
from xiaomusic.utils.security_utils import (
    MAX_PLUGIN_NAME_LENGTH,
    SENSITIVE_MASK,
    build_self_netlocs,
    is_disallowed_ip,
    mask_sensitive_config_dict,
    normalize_netloc,
    parse_self_plugin_url,
    resolve_safe_plugin_path,
    restore_masked_config_fields,
    validate_external_url_sync,
    validate_plugin_name,
    validate_proxy_url,
    validate_upload_music_filename,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_TEST_IP = "93.184.216.34"
PRIVATE_TEST_IP = "192.168.1.50"
LOOPBACK_TEST_IP = "127.0.0.1"
METADATA_TEST_IP = "169.254.169.254"
IPV4_MAPPED_LOOPBACK = "::ffff:127.0.0.1"
FORBIDDEN_TRACKER_PATTERNS = (
    "umami.hanxi.cc",
    "glitchtip.hanxi.cc",
    "gproxy.hanxi.cc",
    "googletagmanager.com",
    "G-Z09NC1K7ZW",
    "xdocs.hanxi.cc/versions.json",
)


def _import_system_utils():
    """在精简环境中导入 system_utils，缺少可选网络库时注入最小占位模块。"""
    stubs = {}
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ModuleNotFoundError:
            stubs["aiohttp"] = types.ModuleType("aiohttp")
    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ModuleNotFoundError:
            req_mod = types.ModuleType("requests")
            req_utils = types.ModuleType("requests.utils")
            req_utils.cookiejar_from_dict = lambda data, **_: data
            req_mod.utils = req_utils
            stubs["requests"] = req_mod
            stubs["requests.utils"] = req_utils

    with mock.patch.dict(sys.modules, stubs):
        import importlib

        import xiaomusic.utils.system_utils as mod

        return importlib.reload(mod)


class _DummyConfig:
    """用于单元测试的最小配置对象。"""

    def __init__(self, conf_path: str, enable_js_plugin: bool = False):
        self.conf_path = conf_path
        self.hostname = "http://192.168.2.5"
        self.port = 8090
        self.public_port = 58090
        self.account = "13800138000"
        self.password = "secret_mi_pass"
        self.cookie = "userId=123; passToken=secret_token"
        self.httpauth_username = "admin"
        self.httpauth_password = "secret_http_pass"
        self.enable_js_plugin = enable_js_plugin


class _DummyXiaoMusic:
    """用于测试 JSPluginManager 的最小宿主对象。"""

    def __init__(self, conf_path: str, enable_js_plugin: bool = False):
        self.config = _DummyConfig(conf_path, enable_js_plugin=enable_js_plugin)


class TestSecurityUtils(unittest.TestCase):
    """覆盖 security_utils 全部 public 方法的单元测试。"""

    def test_normalize_and_build_self_netlocs(self):
        self.assertEqual(normalize_netloc("Example.COM", None, "https"), "example.com:443")
        self.assertEqual(normalize_netloc("::1", 8090, "http"), "[::1]:8090")
        cfg = _DummyConfig("/tmp")
        netlocs = build_self_netlocs(cfg)
        self.assertIn("192.168.2.5:58090", netlocs)
        self.assertIn("127.0.0.1:8090", netlocs)
        self.assertIn("localhost:58090", netlocs)
        self.assertIn("[::1]:8090", netlocs)

    def test_is_disallowed_ip_rules(self):
        self.assertFalse(is_disallowed_ip(PUBLIC_TEST_IP))
        for blocked in (
            LOOPBACK_TEST_IP,
            PRIVATE_TEST_IP,
            METADATA_TEST_IP,
            IPV4_MAPPED_LOOPBACK,
            "0.0.0.0",
            "100.64.0.1",
            "::1",
            "fe80::1",
        ):
            self.assertTrue(is_disallowed_ip(blocked), f"应拦截地址: {blocked}")

        # 即使放行内网，云元数据、未指定地址仍必须拦截
        self.assertFalse(is_disallowed_ip(PRIVATE_TEST_IP, allow_private=True))
        self.assertTrue(is_disallowed_ip(METADATA_TEST_IP, allow_private=True))
        self.assertTrue(is_disallowed_ip("0.0.0.0", allow_private=True))

    def test_validate_proxy_url_async(self):
        cfg = _DummyConfig("/tmp")
        self_netlocs = build_self_netlocs(cfg)

        async def fake_public(_host, _port):
            return [PUBLIC_TEST_IP]

        async def fake_private(_host, _port):
            return [PRIVATE_TEST_IP]

        parsed = asyncio.run(
            validate_proxy_url(
                "https://cdn.example.com/song.mp3",
                self_netlocs=self_netlocs,
                resolver=fake_public,
            )
        )
        self.assertEqual(parsed.hostname, "cdn.example.com")

        for bad_url in (
            "http://192.168.2.5:58090/getsetting",
            "http://127.0.0.1:8090/downloadlog",
            "file:///etc/passwd",
            "http://cdn.example.com/a\r\nb",
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    validate_proxy_url(
                        bad_url, self_netlocs=self_netlocs, resolver=fake_public
                    )
                )

        with self.assertRaises(ValueError):
            asyncio.run(
                validate_proxy_url(
                    "http://internal.lan:9763/audio.mp3",
                    self_netlocs=self_netlocs,
                    resolver=fake_private,
                )
            )

        allowed = asyncio.run(
            validate_proxy_url(
                "http://internal.lan:9763/audio.mp3",
                self_netlocs=self_netlocs,
                allowed_private_netlocs={"internal.lan:9763"},
                resolver=fake_private,
            )
        )
        self.assertEqual(allowed.port, 9763)

    def test_validate_external_url_sync(self):
        cfg = _DummyConfig("/tmp")
        self_netlocs = build_self_netlocs(cfg)
        sync_ok = validate_external_url_sync(
            "https://cdn.example.com/plugin.js",
            self_netlocs=self_netlocs,
            resolver=lambda _h, _p: [PUBLIC_TEST_IP],
        )
        self.assertEqual(sync_ok.hostname, "cdn.example.com")
        with self.assertRaises(ValueError):
            validate_external_url_sync(
                "http://169.254.169.254/latest/meta-data",
                self_netlocs=self_netlocs,
                resolver=lambda _h, _p: [METADATA_TEST_IP],
            )

    def test_parse_self_plugin_url_whitelist(self):
        raw_payload = {"platform": "demo", "id": "123"}
        encoded = base64.b64encode(json.dumps(raw_payload).encode()).decode().rstrip("=")
        parsed = parse_self_plugin_url(f"self:///api/proxy/plugin-url?data={encoded}")
        self.assertEqual(parsed, raw_payload)

        for illegal in (
            "self:///getsetting",
            "self:///downloadlog",
            "http://127.0.0.1:8090/api/proxy/plugin-url?data=e30=",
            "self:///api/proxy/plugin-url",
            "self:///api/proxy/plugin-url?data=WzFd",
        ):
            with self.assertRaises(ValueError):
                parse_self_plugin_url(illegal)

    def test_plugin_name_and_safe_path(self):
        self.assertEqual(validate_plugin_name("my_plugin-1"), "my_plugin-1")
        for bad_name in (
            "",
            "ALL",
            "OpenAPI",
            "../evil",
            "../../etc/passwd",
            "sub/plugin",
            r"sub\plugin",
            ".hidden",
            " lead",
            "a" * (MAX_PLUGIN_NAME_LENGTH + 1),
        ):
            with self.assertRaises(ValueError):
                validate_plugin_name(bad_name)

        with tempfile.TemporaryDirectory() as tmpdir:
            safe_path = resolve_safe_plugin_path(tmpdir, "valid_plugin")
            self.assertEqual(
                os.path.dirname(safe_path), os.path.realpath(tmpdir)
            )
            with self.assertRaises(ValueError):
                resolve_safe_plugin_path(tmpdir, "../escape")

    def test_validate_upload_music_filename(self):
        allowed = (".mp3", ".flac", ".wav")
        self.assertEqual(validate_upload_music_filename("song.MP3", allowed), "song.MP3")
        for bad_name in ("shell.py", "evil.js", "../song.mp3", ".hidden.mp3", "noext"):
            with self.assertRaises(ValueError):
                validate_upload_music_filename(bad_name, allowed)

    def test_mask_and_restore_sensitive_config(self):
        cfg = _DummyConfig("/tmp")
        masked = mask_sensitive_config_dict(
            {
                "password": cfg.password,
                "httpauth_password": cfg.httpauth_password,
                "cookie": cfg.cookie,
            }
        )
        self.assertEqual(masked["password"], SENSITIVE_MASK)
        self.assertEqual(masked["httpauth_password"], SENSITIVE_MASK)
        self.assertEqual(masked["cookie"], SENSITIVE_MASK)

        # 未设置 cookie 时返回空串，避免污染表单
        empty_cookie = mask_sensitive_config_dict({"cookie": ""})
        self.assertEqual(empty_cookie["cookie"], "")

        # 保存占位符时还原原值；显式清空 cookie 允许置空
        restored = restore_masked_config_fields(
            {
                "password": SENSITIVE_MASK,
                "httpauth_password": "",
                "cookie": SENSITIVE_MASK,
            },
            cfg,
        )
        self.assertEqual(restored["password"], cfg.password)
        self.assertEqual(restored["httpauth_password"], cfg.httpauth_password)
        self.assertEqual(restored["cookie"], cfg.cookie)

        cleared = restore_masked_config_fields({"cookie": ""}, cfg)
        self.assertEqual(cleared["cookie"], "")


class TestSystemUtilsAndTelemetryRemoval(unittest.TestCase):
    """验证自更新禁用、cookie 脱敏以及追踪代码已彻底清理。"""

    def test_system_utils_masks_cookie_and_blocks_self_update(self):
        system_utils = _import_system_utils()
        sanitized = system_utils.deepcopy_data_no_sensitive_info(
            {
                "account": "u1",
                "password": "p1",
                "cookie": "passToken=secret",
                "httpauth_password": "hp1",
            }
        )
        self.assertEqual(sanitized["cookie"], SENSITIVE_MASK)
        self.assertEqual(sanitized["password"], SENSITIVE_MASK)

        ret1 = asyncio.run(system_utils.update_version("0.6.1"))
        ret2 = asyncio.run(
            system_utils.download_and_extract("https://example.com/a.tar.gz", "/tmp/x")
        )
        self.assertEqual(ret1, system_utils.ONLINE_UPDATE_DISABLED_MSG)
        self.assertEqual(ret2, system_utils.ONLINE_UPDATE_DISABLED_MSG)

    def test_analytics_is_strict_noop(self):
        logger = logging.getLogger("test_analytics_noop")
        analytics = Analytics(logger, _DummyConfig("/tmp"))
        self.assertIsNone(asyncio.run(analytics.send_startup_event()))
        self.assertIsNone(asyncio.run(analytics.send_daily_event()))
        self.assertIsNone(asyncio.run(analytics.send_play_event("晴天", 240, "LX06")))

    def test_no_trackers_or_author_update_urls_remain(self):
        scan_dirs = [REPO_ROOT / "xiaomusic"]
        for base in scan_dirs:
            for file_path in base.rglob("*"):
                if not file_path.is_file() or file_path.suffix not in (
                    ".py",
                    ".html",
                    ".js",
                ):
                    continue
                content = file_path.read_text(encoding="utf-8", errors="ignore")
                for pattern in FORBIDDEN_TRACKER_PATTERNS:
                    self.assertNotIn(
                        pattern,
                        content,
                        f"{file_path} 中仍残留外部追踪/更新地址: {pattern}",
                    )

        cli_source = (REPO_ROOT / "xiaomusic" / "cli.py").read_text(encoding="utf-8")
        self.assertNotIn("sentry_sdk", cli_source)

    def test_file_router_has_auth_and_no_basic_auth_injection(self):
        file_router = (
            REPO_ROOT / "xiaomusic" / "api" / "routers" / "file.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("get_basic_auth", file_router)
        self.assertNotIn('headers["Authorization"]', file_router)

        tree = ast.parse(file_router)
        func_map = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for endpoint in (
            "get_download_progress",
            "upload_yt_dlp_cookie",
            "upload_music",
            "proxy",
        ):
            src = ast.get_source_segment(file_router, func_map[endpoint]) or ""
            self.assertIn(
                "Depends(verification)",
                src,
                f"路由 {endpoint} 缺少 Depends(verification)",
            )
        proxy_type_src = ast.get_source_segment(
            file_router, func_map["proxy_with_type"]
        ) or ""
        self.assertIn("verification(request, response, credentials)", proxy_type_src)


class TestJSPluginManagerAndNodeSandbox(unittest.TestCase):
    """验证 JS 插件默认关闭、路径穿越拦截、环境变量隔离与 Node 权限模型。"""

    def test_disabled_by_default_and_never_spawns_node(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            host = _DummyXiaoMusic(tmpdir, enable_js_plugin=False)
            manager = JSPluginManager(host)
            self.assertFalse(manager.is_js_plugin_enabled())
            self.assertIsNone(manager.node_process)
            self.assertFalse(manager.download_single_plugin("demo", "https://example.com/a.js"))
            self.assertFalse(manager.load_plugin("demo"))
            self.assertFalse(manager.enable_plugin("demo"))
            refresh_res = manager.refresh_plugin_source()
            self.assertFalse(refresh_res["success"])
            self.assertEqual(refresh_res["error"], JS_PLUGIN_DISABLED_ERROR)

    def test_safe_node_env_and_permission_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            host = _DummyXiaoMusic(tmpdir, enable_js_plugin=False)
            manager = JSPluginManager(host)
            with mock.patch.dict(
                os.environ,
                {
                    "PATH": "/usr/bin",
                    "MI_USER": "secret_user",
                    "MI_PASS": "secret_pass",
                    "XIAOMUSIC_HTTPAUTH_PASSWORD": "secret_http",
                },
                clear=True,
            ):
                safe_env = manager.build_safe_node_env()
                self.assertEqual(safe_env, {"PATH": "/usr/bin"})

            runner_path = str(REPO_ROOT / "xiaomusic" / "js_plugin_runner.js")
            cmd_perm = manager.build_node_command(runner_path, supports_permission=True)
            self.assertIn(NODE_PERMISSION_FLAG, cmd_perm)
            self.assertTrue(any(arg.startswith("--allow-fs-read=") for arg in cmd_perm))
            self.assertFalse(any("--allow-fs-write" in arg for arg in cmd_perm))
            self.assertFalse(any("--allow-child-process" in arg for arg in cmd_perm))

            cmd_fallback = manager.build_node_command(
                runner_path, supports_permission=False
            )
            self.assertNotIn(NODE_PERMISSION_FLAG, cmd_fallback)

    def test_uninstall_blocks_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            host = _DummyXiaoMusic(tmpdir, enable_js_plugin=False)
            manager = JSPluginManager(host)
            victim = Path(tmpdir) / "victim.js"
            victim.write_text("do not delete", encoding="utf-8")
            with self.assertRaises(ValueError):
                manager.uninstall_plugin("../victim")
            self.assertTrue(victim.exists())

    def test_node_permission_and_vm_code_generation_block(self):
        runner_js = (REPO_ROOT / "xiaomusic" / "js_plugin_runner.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("strings: false", runner_js)
        self.assertNotIn("00-plugin_debug.log", runner_js)

        script = (
            "const vm=require('vm');"
            "const ctx=vm.createContext(Object.create(null),"
            "{codeGeneration:{strings:false,wasm:false}});"
            "let escaped=false;"
            "try{vm.runInContext('this.constructor.constructor(\"return process\")()',ctx);escaped=true;}"
            "catch(e){}"
            "console.log(JSON.stringify({escaped}));"
        )
        res = subprocess.run(
            ["node", "--permission", "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(res.stdout.strip()), {"escaped": False})


if __name__ == "__main__":
    unittest.main()
