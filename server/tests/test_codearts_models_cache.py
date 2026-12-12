"""CodeArts 适配器对 `/v1/models` 的缓存。

上游 codearts2api 每收到一次 `/v1/models`，都会在后台对「还没有可用性结论」的
账号×模型各发一次**真实的最小补全**（`handler.go`：`modelList` → `probeUnknownAsync`
→ `runProbes`），而结论 30 分钟就过期。面板的「模型」「模型目录」「聊天测试台」
三个端点都会调到这里，等于每打开一次页面就烧一次积分。

2026-12-12 给适配器加了缓存，这里钉住：缓存期内只问上游一次；过期后会再问；
拿不到结果或结果不成形时不缓存；调用方改返回值不会污染缓存。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.qtgcore.adapters import codearts  # noqa: E402

DATA = [{"id": "kimi-k3"}, {"id": "glm-5.3"}]


def _adapter() -> codearts.CodeArtsAdapter:
    settings = SimpleNamespace(codearts_base="http://127.0.0.1:9",
                               codearts_api_key_file="/nonexistent",
                               breaker_fail_threshold=3, breaker_cooldown_sec=30.0)
    return codearts.CodeArtsAdapter(settings)


class ModelsCacheTests(unittest.IsolatedAsyncioTestCase):

    async def test_upstream_asked_once_within_ttl(self):
        adapter = _adapter()
        adapter._api = mock.AsyncMock(return_value={"data": DATA})
        first = await adapter.models()
        second = await adapter.models()
        self.assertEqual(adapter._api.await_count, 1)
        self.assertEqual(first, second)
        self.assertEqual(first, {"data": DATA})

    async def test_cache_expires_after_ttl(self):
        adapter = _adapter()
        adapter._api = mock.AsyncMock(return_value={"data": DATA})
        await adapter.models()
        cached_at, payload = adapter._models_cache
        # 把缓存时间拨到 TTL 之前，不依赖真实时钟、也不去 patch time.monotonic
        adapter._models_cache = (cached_at - codearts.MODELS_CACHE_TTL - 1, payload)
        await adapter.models()
        self.assertEqual(adapter._api.await_count, 2)

    async def test_failure_is_not_cached(self):
        adapter = _adapter()
        adapter._api = mock.AsyncMock(side_effect=[None, {"data": DATA}])
        self.assertEqual(await adapter.models(), {"data": []})
        self.assertEqual(await adapter.models(), {"data": DATA})
        self.assertEqual(adapter._api.await_count, 2)

    async def test_malformed_payload_is_not_cached(self):
        for bad in ({"data": "not-a-list"}, {"data": None}, {"unexpected": 1}, "text"):
            adapter = _adapter()
            adapter._api = mock.AsyncMock(return_value=bad)
            self.assertEqual(await adapter.models(), {"data": []}, bad)
            self.assertIsNone(adapter._models_cache, bad)

    async def test_caller_cannot_mutate_the_cache(self):
        adapter = _adapter()
        adapter._api = mock.AsyncMock(return_value={"data": DATA})
        first = await adapter.models()
        first["data"].append({"id": "injected"})
        first["data"][0]["id"] = "changed"
        first["data"] = []
        second = await adapter.models()
        self.assertEqual(second, {"data": DATA})
        self.assertEqual(adapter._api.await_count, 1)

    async def test_each_request_is_shaped_like_before(self):
        """缓存只是少打上游，返回形状不能变（下游 `_norm_models` 依赖它）。"""
        adapter = _adapter()
        adapter._api = mock.AsyncMock(return_value={"data": DATA, "object": "list"})
        out = await adapter.models()
        self.assertEqual(set(out), {"data"})
        self.assertEqual([m["id"] for m in out["data"]], ["kimi-k3", "glm-5.3"])


if __name__ == '__main__':
    unittest.main()
