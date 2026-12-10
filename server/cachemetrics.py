"""Request cache incidence, distinct from token-weighted cache efficiency."""
from __future__ import annotations


def request_rates(query, since: int, realm: str | None, dimension: str,
                  *, normalize_models: bool = True,
                  platform: str | None = None) -> dict:
    """按模型或密钥统计「带缓存观测的请求里，命中缓存的比例」。

    `platform` 非空时只统计该入口平台的请求。空串的行（`platform` 列上线前的
    历史日志）按 workbuddy 归类 —— 与 `db.platform_of_row` 及用量表的
    `COALESCE(NULLIF(platform,''),'workbuddy')` 同一套规则，三处不能各说各话
    （否则「今日 Token」与「缓存命中率」会落在不同的行集合上）。
    """
    model = "CASE WHEN model LIKE 'cn:%' THEN substr(model, 4) ELSE model END" if normalize_models else 'model'
    group = {'model': model, 'key': 'key_id'}[dimension]
    plat = (platform or '').strip().lower()
    pf = "AND COALESCE(NULLIF(platform,''),'workbuddy')=? " if plat else ''
    rows = query(
        f'SELECT {group}, SUM(CASE WHEN cache_hit_tokens>0 THEN 1 ELSE 0 END), COUNT(*) '
        'FROM request_logs WHERE ts>=? '
        "AND protocol IN ('openai','anthropic','responses') "
        "AND typeof(cache_hit_tokens)='integer' AND cache_hit_tokens>=0 "
        "AND typeof(cache_miss_tokens)='integer' AND cache_miss_tokens>=0 "
        'AND (cache_hit_tokens>0 OR cache_miss_tokens>0) '
        + ('AND realm=? ' if realm else '') + pf + f'GROUP BY {group}',
        (since,) + ((realm,) if realm else ()) + ((plat,) if plat else ()),
    )
    return {(row[0] or '未知') if dimension == 'model' else row[0]: {
        'cache_hit_requests': int(row[1]),
        'cache_observed_requests': int(row[2]),
        'cache_request_hit_rate': round(row[1] / row[2], 6),
    } for row in rows}


UNKNOWN_REQUEST_RATE = {
    'cache_hit_requests': 0, 'cache_observed_requests': 0, 'cache_request_hit_rate': None,
}
