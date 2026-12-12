"""密钥导出 / 导入配置该走哪个平台入口（`routers.keys._export_platform`）。

背景（2026-12-12 审阅）：`_config_context` 此前只认 trae。只勾 CodeArts 的密钥被
当成 WorkBuddy 导出成 `/v1` 入口，而 `keysvc.validate` 是按「入口平台 ∈ 密钥平台」
放行的，于是客户端每个请求都是 403 `platform_not_allowed`。

这里钉住两件事：

1. **平台判定**是纯函数：单一直连平台走自己，其余（WorkBuddy、多平台、脏值）走 `/v1`。
2. **`_config_context` 的产出**：baseUrl 前缀、裸模型名、供应商命名与平台一致。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers import keys  # noqa: E402


class ExportPlatformTests(unittest.TestCase):

    def test_single_direct_platform_uses_its_own_entry(self):
        self.assertEqual(keys._export_platform(['trae']), 'trae')
        self.assertEqual(keys._export_platform(['codearts']), 'codearts')

    def test_workbuddy_and_multi_platform_keys_stay_on_v1(self):
        """`/v1` 是 WorkBuddy 入口；多平台密钥含 WorkBuddy 或不含，都不该被改写成别的平台。"""
        self.assertEqual(keys._export_platform(['workbuddy']), 'workbuddy')
        self.assertEqual(keys._export_platform(['workbuddy', 'trae']), 'workbuddy')
        self.assertEqual(keys._export_platform(['trae', 'codearts']), 'workbuddy')
        self.assertEqual(keys._export_platform(['codearts', 'trae']), 'workbuddy')

    def test_missing_or_malformed_is_workbuddy(self):
        for bad in (None, [], [''], [123], [None], 'trae'):
            self.assertEqual(keys._export_platform(bad), 'workbuddy', bad)


class ConfigContextTests(unittest.TestCase):
    """验证产出本身：只改判定函数而忘了下游（baseUrl、模型名、命名）同样会坏。"""

    def _ctx(self, platforms, models):
        body = keys.ExportIn(client='zcode', token='sk-' + '0' * 32,
                             base_url='http://panel.example',
                             models=models, default_model=models[0])
        resolved = {'platforms': platforms, 'realm': 'cn', 'name': 'k1',
                    'prefix': 'sk-000000000'}
        with mock.patch.object(keys.keysvc, 'resolve', return_value=resolved), \
                mock.patch.object(keys, '_export_models', return_value=list(models)), \
                mock.patch.object(keys, '_trae_context_windows', return_value={}):
            return keys._config_context(body, mock.Mock())

    def test_codearts_only_key_exports_codearts_entry_with_bare_names(self):
        ctx = self._ctx(['codearts'], ['cn:kimi-k3', 'glm-5.3'])
        self.assertEqual(ctx['platform'], 'codearts')
        self.assertTrue(ctx['base_url'].endswith('/codearts/v1'), ctx['base_url'])
        self.assertEqual(ctx['models'], ['kimi-k3', 'glm-5.3'])
        self.assertEqual(ctx['default_model'], 'kimi-k3')
        self.assertTrue(ctx['name'].startswith('CodeArts'), ctx['name'])

    def test_trae_only_key_keeps_trae_entry(self):
        ctx = self._ctx(['trae'], ['cn:glm-5.3'])
        self.assertEqual(ctx['platform'], 'trae')
        self.assertTrue(ctx['base_url'].endswith('/trae/v1'), ctx['base_url'])
        self.assertEqual(ctx['models'], ['glm-5.3'])

    def test_multi_platform_key_stays_on_v1_with_prefixed_names(self):
        ctx = self._ctx(['workbuddy', 'trae'], ['cn:glm-5.3'])
        self.assertEqual(ctx['platform'], 'workbuddy')
        self.assertTrue(ctx['base_url'].endswith('/v1'), ctx['base_url'])
        self.assertEqual(ctx['models'], ['cn:glm-5.3'])

    def test_subpath_deployment_keeps_its_prefix(self):
        """面板部署在子路径下时，只把结尾的 /v1 换成 /<平台>/v1，不能吃掉前缀。"""
        body = keys.ExportIn(client='zcode', token='sk-' + '0' * 32,
                             base_url='http://panel.example/manager/',
                             models=['m'], default_model='m')
        with mock.patch.object(keys.keysvc, 'resolve',
                               return_value={'platforms': ['codearts'], 'realm': 'cn',
                                             'name': 'k1', 'prefix': 'sk-000000000'}), \
                mock.patch.object(keys, '_export_models', return_value=['m']):
            ctx = keys._config_context(body, mock.Mock())
        self.assertEqual(ctx['base_url'], 'http://panel.example/manager/codearts/v1')


if __name__ == '__main__':
    unittest.main()
