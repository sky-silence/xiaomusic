"""验证在线自更新与无校验压缩包覆盖已被安全禁用。"""

import asyncio
import sys
import types
import unittest
from unittest import mock


def _load_system_utils():
    """在未安装全部可选依赖的环境中安全加载 system_utils。"""
    stubs = {}
    for mod_name in ("aiohttp", "requests"):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ModuleNotFoundError:
                mod = types.ModuleType(mod_name)
                if mod_name == "requests":
                    utils_mod = types.ModuleType("requests.utils")
                    utils_mod.cookiejar_from_dict = lambda data, **_: data
                    mod.utils = utils_mod
                    stubs["requests.utils"] = utils_mod
                stubs[mod_name] = mod

    with mock.patch.dict(sys.modules, stubs):
        import importlib

        import xiaomusic.utils.system_utils as mod

        return importlib.reload(mod)


class TestOnlineUpdateDisabled(unittest.TestCase):
    """验证自更新接口不会再向外部代理下载并覆盖代码。"""

    def test_update_version_is_disabled(self):
        system_utils = _load_system_utils()
        result = asyncio.run(system_utils.update_version("0.6.1", lite=True))
        self.assertEqual(result, system_utils.ONLINE_UPDATE_DISABLED_MSG)

    def test_download_and_extract_is_disabled(self):
        system_utils = _load_system_utils()
        result = asyncio.run(
            system_utils.download_and_extract("https://example.com/app.tar.gz", "./tmp/app")
        )
        self.assertEqual(result, system_utils.ONLINE_UPDATE_DISABLED_MSG)


if __name__ == "__main__":
    unittest.main()
