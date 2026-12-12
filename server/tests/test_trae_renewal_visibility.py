"""Trae 令牌续期巡检（`services.traerefresh`）的任务日志留痕。

aiwork 的调度状态（`crates/aiwork-core/src/scheduler.rs`）是**整条覆盖**写的：

  · 成功 `mark_run`：写 `last_run_ts` + `last_ok: true`，并清掉 `last_fail_ts`；
  · 失败 `mark_fail`：写 `last_fail_ts` + `last_ok: false`，那条里**没有** `last_run_ts`。

2026-12-12 修的两处，这里钉住：

1. **失败也留痕**。原先只盯 `last_run_ts`，失败之后那一格是空的，巡检把它当成
   「任务尚无执行记录」静默返回——续期失败不留任何痕迹。
2. **失败判定读结构化的 `last_ok`**。原先是在摘要文案里找「失败 0」，上游换个措辞就误判。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import traerefresh  # noqa: E402

T0 = 1_766_000_000_000          # 任意一个毫秒时间戳
HOUR = 3_600_000


def _row(**overrides):
    row = {'key': traerefresh.TASK_KEY, 'enabled': True, 'time': '05:30',
           'last_run_ts': None, 'last_fail_ts': None, 'last_ok': None,
           'last_summary': None}
    row.update(overrides)
    return row


class TickTests(unittest.IsolatedAsyncioTestCase):

    async def _tick(self, row, seen):
        written: list = []
        with mock.patch.object(traerefresh, '_raw_row',
                               mock.AsyncMock(return_value=row)), \
                mock.patch.object(traerefresh, '_seen', return_value=seen), \
                mock.patch.object(traerefresh, '_save_seen') as saved, \
                mock.patch.object(traerefresh.db, 'add_task_logs',
                                  side_effect=written.extend):
            result = await traerefresh.tick(object())
        return result, written, saved

    async def test_success_advancing_watermark_logs_ok(self):
        result, written, saved = await self._tick(
            _row(last_run_ts=T0, last_ok=True,
                 last_summary='续期 1，跳过 2，无凭据 0，失败 0'),
            seen=T0 - HOUR)
        self.assertTrue(result['new'])
        self.assertFalse(result['failed'])
        self.assertEqual([w['level'] for w in written], ['ok'])
        self.assertIn('完成', written[0]['message'])
        self.assertEqual(written[0]['dedup_key'], f'{traerefresh.TASK_KEY}:{T0}')
        saved.assert_called_once_with(T0)

    async def test_failure_without_last_run_ts_is_logged_as_warn(self):
        """aiwork 失败时整条覆盖，`last_run_ts` 为空——这是修复的核心场景。"""
        result, written, saved = await self._tick(
            _row(last_fail_ts=T0, last_ok=False,
                 last_summary='续期 0，跳过 0，无凭据 0，失败 3'),
            seen=T0 - HOUR)
        self.assertTrue(result['new'])
        self.assertTrue(result['failed'])
        self.assertEqual([w['level'] for w in written], ['warn'])
        self.assertIn('失败', written[0]['message'])
        self.assertEqual(written[0]['dedup_key'], f'{traerefresh.TASK_KEY}:{T0}')
        saved.assert_called_once_with(T0)

    async def test_older_failure_than_seen_watermark_is_not_new(self):
        """失败时间早于已见水位（比如之后已经成功过并记过账）→ 不重复记。"""
        result, written, saved = await self._tick(
            _row(last_fail_ts=T0 - HOUR, last_ok=False, last_summary='x'), seen=T0)
        self.assertFalse(result['new'])
        self.assertEqual(written, [])
        saved.assert_not_called()

    async def test_nothing_new_writes_nothing(self):
        result, written, saved = await self._tick(
            _row(last_run_ts=T0, last_ok=True, last_summary='x'), seen=T0)
        self.assertFalse(result['new'])
        self.assertEqual(written, [])
        saved.assert_not_called()

    async def test_never_ran_writes_nothing(self):
        result, written, saved = await self._tick(_row(), seen=0)
        self.assertFalse(result['new'])
        self.assertEqual(written, [])
        saved.assert_not_called()

    async def test_garbage_timestamp_is_treated_as_absent(self):
        """时间戳不是数字时按「没有」处理，不抛、也不记。"""
        result, written, _ = await self._tick(_row(last_run_ts='abc', last_ok='maybe'), seen=0)
        self.assertFalse(result['new'])
        self.assertEqual(written, [])

    async def test_upstream_unavailable(self):
        with mock.patch.object(traerefresh, '_raw_row', mock.AsyncMock(return_value=None)):
            result = await traerefresh.tick(object())
        self.assertFalse(result['ok'])


class RunFailedTests(unittest.TestCase):

    def test_reads_structured_last_ok(self):
        self.assertFalse(traerefresh._run_failed(T0, 0, {'last_ok': True}))
        self.assertTrue(traerefresh._run_failed(0, T0, {'last_ok': False}))

    def test_summary_wording_does_not_matter(self):
        """摘要里没有「失败 0」也不再被当成失败：判定不看文案。"""
        self.assertFalse(traerefresh._run_failed(T0, 0, {'last_ok': True, 'last_summary': 'ok'}))

    def test_falls_back_to_timestamps_when_last_ok_is_missing(self):
        """老版本 aiwork 不带 last_ok：失败时间不早于成功时间就算失败。"""
        self.assertTrue(traerefresh._run_failed(T0 - 5, T0, {}))
        self.assertFalse(traerefresh._run_failed(T0, T0 - 5, {}))

    def test_no_evidence_at_all_counts_as_failure(self):
        """宁可多一条警告，也不把「不知道」说成没事。"""
        self.assertTrue(traerefresh._run_failed(0, 0, {}))

    def test_ts_ms(self):
        self.assertEqual(traerefresh._ts_ms({'x': T0}, 'x'), T0)
        self.assertEqual(traerefresh._ts_ms({'x': None}, 'x'), 0)
        self.assertEqual(traerefresh._ts_ms({'x': 'abc'}, 'x'), 0)
        self.assertEqual(traerefresh._ts_ms({'x': -5}, 'x'), 0)
        self.assertEqual(traerefresh._ts_ms({}, 'x'), 0)


if __name__ == '__main__':
    unittest.main()
