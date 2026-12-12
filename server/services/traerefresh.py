"""Trae 令牌自动续期的**状态可见性**（可观测性补口，不改续期行为）。

## 为什么需要这个模块

Trae 的令牌续期不在管理端做，而在 aiwork（Rust 引擎，127.0.0.1:8080）自带的调度
任务 `trae-jwt-renew`（默认每天 05:30，48 小时惰性门）里做。它今天跑没跑、刷了
几个号、跳过了几个，结果只在 aiwork 的 `scheduler_status` 里 —— 面板上完全没有。

后果是实打实的：2026-12-10 用户点「一键刷新令牌」看到有效期不动，只能判断成
「按钮坏了」。真实原因是账号列表那一列读了错字段（已修），但**「自动续期到底
在不在跑」这个问题本身，面板也回答不了**。这个模块把答案写进「任务日志」。

## 做什么

每 10 分钟读一次 aiwork 的 `scheduler_status`，取出 `trae-jwt-renew` 那一项：

  · 最近一次执行（成功看 `last_run_ts`、失败看 `last_fail_ts`，取较大的）比上次
    见到的更新 → 说明又跑了一轮，落一条任务日志（成功 ok，失败 warn）；
  · 首次启动（本端没有任何记录）→ 把**最近一次**的结果补一条并标明「最近一次」，
    让用户立刻能看见，而不是等到明天 05:30 才有第一条。

2026-12-12 修了两处：一是失败也留痕——aiwork 写状态是整条覆盖，失败的那条不带
`last_run_ts`，原先只盯这一个字段，失败会被当成「尚无执行记录」静默跳过；
二是失败判定改读结构化的 `last_ok`，原先是在摘要文案里找「失败 0」。

## 不做什么

不改 aiwork 的排程、不碰令牌、失败不重试。续期本身由 aiwork 负责（它还带 401
自愈与失效标记）；本模块只读状态并留痕，出错也只记日志。
"""
from __future__ import annotations

import asyncio
import logging
import time

from .. import db

logger = logging.getLogger(__name__)

#: aiwork 里那个任务的 key（`crates/aiwork-core/src/scheduler.rs` 的 TASKS 表）。
TASK_KEY = 'trae-jwt-renew'

#: 巡检间隔。调度任务每天一次，10 分钟足够及时，又不至于频繁打上游管理面。
POLL_SECONDS = 600

#: 启动后先等一会儿再首次巡检：让 lifespan 里其它初始化（上游连接、锁）先就位。
FIRST_TICK_DELAY_SECONDS = 20

#: 已见到的水位（毫秒，`max(last_run_ts, last_fail_ts)`）。0 = 从未记录（首次启动）。
_SEEN_SETTING = 'trae_jwt_renew.seen_ts'

_loop_task: asyncio.Task | None = None


def _seen() -> int:
    try:
        return int(db.get_setting(_SEEN_SETTING, 0) or 0)
    except Exception:  # noqa: BLE001 - 读不到就当没有记录，不影响主流程
        return 0


def _save_seen(ts: int) -> None:
    try:
        db.set_setting(_SEEN_SETTING, int(ts))
    except Exception:  # noqa: BLE001
        logger.warning('保存 trae 续期水位失败（下次会重复记一条，无害）')


async def _raw_row(rt) -> dict | None:
    """读 aiwork 的调度状态，取出 Trae 续期那一项。取不到返回 None（不猜）。"""
    adapter = getattr(rt, 'trae', None)
    if adapter is None:
        return None
    try:
        payload = await adapter._cmd('scheduler_status', required=False)
    except Exception as exc:  # noqa: BLE001 - 上游抖动不该让巡检挂掉
        logger.debug('读 aiwork 调度状态失败：%s', exc)
        return None
    if not isinstance(payload, dict):
        return None
    rows = payload.get('data')
    if isinstance(rows, dict):
        rows = rows.get('tasks')
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and str(row.get('key') or '') == TASK_KEY:
            return row
    return None


def _summary_of(row: dict) -> str:
    raw = row.get('last_summary')
    if isinstance(raw, dict):               # 有些任务把结果写成 JSON
        parts = [f'{k} {v}' for k, v in raw.items()
                 if k in ('refreshed', 'skipped', 'failed', 'no_refresh_token')]
        return '，'.join(parts) or str(raw)[:200]
    return str(raw or '').strip()[:200]


async def status(rt) -> dict:
    """对外形状：续期任务是否启用、上次跑的结果。端点与巡检共用这一份。

    取不到上游状态时返回 `ok=False` + `reason` —— 与「跑了但跳过」严格区分：
    前者是「看不到」，后者是「看到了、不需要刷」。混成同一个 `ok` 会让面板
    把「读不到」显示成「一切正常」（这正是本模块要消除的那类谎话）。
    """
    row = await _raw_row(rt)
    if row is None:
        return {'ok': False, 'platform': 'trae', 'task': TASK_KEY,
                'reason': 'aiwork 未返回 trae-jwt-renew 状态'}
    return {
        'ok': True,
        'platform': 'trae',
        'task': TASK_KEY,
        'enabled': bool(row.get('enabled')),
        'time': row.get('time'),
        'mode': row.get('mode'),
        'last_run_ts': row.get('last_run_ts'),
        'last_fail_ts': row.get('last_fail_ts'),
        'last_run_date': row.get('last_run_date'),
        'last_ok': row.get('last_ok'),
        'last_summary': _summary_of(row),
    }


def _ts_ms(row: dict, name: str) -> int:
    """读一个毫秒时间戳字段；缺失或不是数字按 0（= 没有记录）。"""
    try:
        value = int(row.get(name) or 0)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _run_failed(ran_at: int, failed_at: int, row: dict) -> bool:
    """最近一次执行是否失败。

    aiwork 的 `last_ok` 是结构化的布尔值（`scheduler.rs` 的 mark_run / mark_fail
    都会写），优先读它。老版本 aiwork 不带这个字段时退回按两个时间戳的先后判断：
    失败时间不早于成功时间，最近一次就是失败；两个都没有就按失败记（宁可多一条
    警告，不把不知道说成没事）。
    """
    last_ok = row.get('last_ok')
    if isinstance(last_ok, bool):
        return not last_ok
    if ran_at or failed_at:
        return failed_at >= ran_at
    return True


async def tick(rt) -> dict:
    """巡检一次。返回给人看的结果（也方便测试与排查）。"""
    row = await _raw_row(rt)
    if row is None:
        return {'ok': False, 'reason': 'aiwork 未返回 trae-jwt-renew 状态'}

    # 水位取「最近一次成功」与「最近一次失败」里较大的那个。
    #
    # aiwork 写状态是整条覆盖：成功（mark_run）写 last_run_ts 并清掉 last_fail_ts；
    # 失败（mark_fail）写 last_fail_ts，且那条里**没有 last_run_ts**。只看
    # last_run_ts 的话，失败之后那一格是空的，巡检会把它当成「任务尚无执行记录」。
    ran_at = _ts_ms(row, 'last_run_ts')
    failed_at = _ts_ms(row, 'last_fail_ts')
    mark = max(ran_at, failed_at)
    if mark <= 0:
        return {'ok': True, 'new': False, 'reason': '任务尚无执行记录'}

    seen = _seen()
    if mark <= seen:
        return {'ok': True, 'new': False, 'last_run_ts': ran_at,
                'last_fail_ts': failed_at}

    failed = _run_failed(ran_at, failed_at, row)
    # 首次启动：把最近一次的结果补进去，让用户马上看到状态。
    seeding = seen == 0
    summary = _summary_of(row) or '（上游未给出明细）'
    when = time.strftime('%m-%d %H:%M', time.localtime(mark / 1000.0))
    sched_at = str(row.get('time') or '05:30')
    verb = '失败' if failed else '完成'
    head = f'Trae JWT 自动续期（每日 {sched_at}）'
    message = (f'{head}· 最近一次 {when} {verb}：{summary}' if seeding
               else f'{head}：{when} {verb}，{summary}')
    db.add_task_logs([{
        'ts': int(mark / 1000.0),
        'uid': TASK_KEY,
        'kind': 'keepalive',
        'level': 'warn' if failed else 'ok',
        'credits': 0,
        'message': message,
        # 同一次调度只记一条（重复巡检命中同一个时间戳时不重复插入）
        'dedup_key': f'{TASK_KEY}:{mark}',
    }])
    _save_seen(mark)
    return {'ok': True, 'new': True, 'last_run_ts': ran_at, 'last_fail_ts': failed_at,
            'failed': failed, 'seeding': seeding, 'message': message}


async def _run(rt) -> None:
    await asyncio.sleep(FIRST_TICK_DELAY_SECONDS)
    while True:
        try:
            await tick(rt)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 旁路观测，永不因自身异常打断循环
            logger.exception('Trae 续期状态巡检失败（不影响续期本身）')
        await asyncio.sleep(POLL_SECONDS)


def start_scheduler(rt) -> bool:
    """启动巡检。`rt` 为 qtgcore 运行时（None 表示控制面没起来，直接跳过）。"""
    global _loop_task
    if rt is None:
        return False
    if _loop_task is not None and not _loop_task.done():
        return False
    _loop_task = asyncio.create_task(_run(rt))
    logger.info('Trae 续期状态巡检已启动（每 %d 秒读一次 aiwork 调度状态）',
                POLL_SECONDS)
    return True


async def stop_scheduler() -> None:
    global _loop_task
    task, _loop_task = _loop_task, None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        logger.exception('停止 Trae 续期状态巡检时出错')
