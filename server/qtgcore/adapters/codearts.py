"""CodeArts（华为云码道）适配器。

上游是 [codearts2api](https://github.com/HITZY2002/codearts2api)（Go，单文件
静态二进制，默认 `127.0.0.1:7866`）：它自己维护账号池、DPoP/STS 续期、并发与
OpenAI 兼容数据面。qtg 在这里的角色与 Trae/豆包工作**同构**：聚合展示 + 受控
写入 + 统一入口，不重造上游那套状态机。

## 鉴权

上游只有一把**自己的** API Key（`CA2A_API_KEY`），每个请求带
`Authorization: Bearer <key>`；没有会话/Cookie 概念。所以：

- `_credentials()` 读密钥文件（与数据面 `_THREEWAY_SPEC` 同一份）；
- `authenticate()` 只校验「密钥文件存在且非空」，**不发网络**——
  密钥错了会在第一个真实请求上以 401 暴露，那比在启动时静默重试清楚；
- 请求一律 `auth=False`：这把 key 不会「过期后自动换一把」，
  401 重试没有意义，只会把一次错误放大成两次。

## 账号操作（上游 `/admin/api/*`，读自 codearts2api 源码逐条核对）

| 用途 | 上游入口 |
|---|---|
| 账号池 + 统计 | `GET /admin/api/overview` |
| 历史请求 | `GET /admin/api/history` |
| 积分余额 | `GET /admin/api/credits/balance` |
| 签到/新手领取 | `POST /admin/api/checkin` |
| 保活/续期 | `POST /admin/api/keepalive` |
| 重载账号目录 | `POST /admin/api/reload` |
| 启停 | `POST /admin/api/accounts/enable` / `disable` |
| 清冷却 | `POST /admin/api/accounts/clear-cooldown` |
| 删除 | `POST /admin/api/accounts/delete` |
| 授权 | `POST /admin/api/oauth/start` / `poll` / `import-callback` |
| 模型 | `GET /v1/models` |

写路径一律 `retry=False`：启停/删除/签到都**不是幂等**操作，超时重放可能
把一个「已经生效」的动作再执行一次。
"""
from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..errors import UpstreamError
from ..config import Settings
from .base import BaseAdapter

#: `/v1/models` 结果的缓存时长（秒）。为什么必须有，见 `CodeArtsAdapter.models`。
MODELS_CACHE_TTL = 600.0


def _text(value: Any, limit: int = 300) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _safe_uid(value: Any) -> str:
    """账号 id 白名单：上游按 uid 定位账号，不能把任意字符串拼进请求体。"""
    uid = _text(value, 128).strip()
    if not uid:
        raise ValueError("缺少账号 id")
    if not all(c.isalnum() or c in "-_." for c in uid):
        raise ValueError("账号 id 含非法字符")
    return uid


class CodeArtsAdapter(BaseAdapter):
    name = "codearts"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings.codearts_base, settings)
        self.cfg = settings
        # (取到时的 monotonic 秒, 结果)。None = 还没有缓存。
        self._models_cache: tuple[float, Dict[str, Any]] | None = None

    # ---------------------------------------------------------------- 鉴权
    def _credentials(self) -> str:
        try:
            return Path(self.cfg.codearts_api_key_file).read_text(
                encoding="utf-8").strip()
        except OSError:
            return ""

    async def authenticate(self) -> None:
        key = self._credentials()
        if not key:
            raise UpstreamError(
                f"CodeArts 上游密钥缺失: {self.cfg.codearts_api_key_file}")
        # 上游用固定 Bearer key，没有会话可建。这里只把 key 设成客户端默认头，
        # 之后每个请求都自带；不覆盖调用方显式传的头（本适配器不发那种请求）。
        self.client.headers["Authorization"] = f"Bearer {key}"

    async def _api(self, method: str, path: str, *, json_body: Any = None,
                   params: Optional[Dict[str, Any]] = None,
                   retry: bool = True, required: bool = True) -> Any:
        """管理接口调用。

        `auth=True` 是为了让 `ensure_auth` 在第一次调用时把 Bearer 头装上去；
        上游的 key 不会中途变化，所以不存在「重登」语义。
        """
        return await self._json(method, path, json_body=json_body, params=params,
                                retry=retry, required=required)

    # ---------------------------------------------------------------- 健康
    async def healthz(self) -> bool:
        """`/healthz` 返回纯文本 `ok`（不是 JSON），且不需要授权。"""
        try:
            resp = await self._request("GET", "/healthz", auth=False, retry=False)
        except Exception:  # noqa: BLE001 - 健康探针不抛给调用方
            return False
        return resp.status_code == 200 and resp.text.strip().lower().startswith("ok")

    async def health(self) -> Dict[str, Any]:
        started = time.monotonic()
        up = await self.healthz()
        return {
            "up": bool(up),
            "latency_ms": int((time.monotonic() - started) * 1000),
            "last_error": "" if up else "health_not_ok",
            "engine": "codearts",
        }

    # ---------------------------------------------------------------- 只读
    async def overview(self) -> Dict[str, Any]:
        """原样透传上游字段；映射只在 `service.map_codearts_account()` 一处。

        上游这个端点会顺带刷新过期（>45s）的积分快照，所以「打开账号页就看到
        真实余额」不需要额外请求。
        """
        body = await self._api("GET", "/admin/api/overview")
        if not isinstance(body, dict):
            raise UpstreamError("CodeArts 上游 overview 响应格式无效")
        accounts = body.get("accounts")
        return {
            "accounts": accounts if isinstance(accounts, list) else [],
            "stats": body.get("stats") if isinstance(body.get("stats"), dict) else {},
            "schedule": body.get("schedule") if isinstance(body.get("schedule"), dict) else {},
            "region": _text(body.get("region"), 16),
        }

    async def models(self) -> Dict[str, Any]:
        """`/v1/models`：OpenAI 形状，字段名与 qtg 的 `_norm_models` 兼容。

        结果缓存 `MODELS_CACHE_TTL` 秒（2026-12-12）。上游每收到一次 `/v1/models`，
        都会在后台对「还没有可用性结论」的账号×模型各发一次**真实的最小补全**
        （codearts2api `handler.go`：`modelList` → `probeUnknownAsync` → `runProbes`），
        而结论 30 分钟就过期。面板的「模型」「模型目录」「聊天测试台」三个端点都
        走这里，等于每打开一次页面就烧一次积分——和摘掉定时探测器要解决的是同一个
        问题，当时漏了这条按需触发的路径。根因要在 Go 侧修；这里先让管理端在缓存
        期内最多问上游一次。拿不到结果不缓存，下一次照常重试。
        """
        now = time.monotonic()
        cached = self._models_cache
        if cached is not None and now - cached[0] < MODELS_CACHE_TTL:
            # 调用方拿到的是可以随意改的普通 dict，深拷贝一份，别让它原地改写缓存
            return copy.deepcopy(cached[1])
        body = await self._api("GET", "/v1/models", required=False)
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            return {"data": []}
        out = {"data": body["data"]}
        self._models_cache = (now, out)
        return copy.deepcopy(out)

    async def usage(self, days: int = 14) -> Dict[str, Any]:
        """**如实报不支持**。

        上游有 `/admin/api/history`（请求流水），但没有按天聚合的 token 用量，
        也没有 credits_daily。补齐一个「看起来真实」的 0 曲线比不显示更误导，
        所以这里返回 `unsupported`，由统计页改用 qtg 自己的转发量。
        """
        return {
            "usage": [],
            "credits_daily": [],
            "unsupported": ["usage", "credits"],
            "note": "CodeArts 上游不提供按天用量/积分统计，qtg 不伪造这两项",
        }

    async def settings(self) -> Dict[str, Any]:
        """上游没有可编辑的配置面（配置在它的 config.json 里）。"""
        return {}

    async def keys(self) -> Dict[str, Any]:
        """上游只有一把数据面 key，没有密钥管理面。"""
        return {"keys": [], "unsupported": True,
                "note": "CodeArts 上游只有一把数据面 API Key，没有密钥管理接口"}

    async def logs(self, limit: int = 150) -> Dict[str, Any]:
        body = await self._api("GET", "/admin/api/history",
                               params={"limit": max(1, min(500, int(limit)))},
                               required=False)
        rows = body.get("items") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            rows = body.get("history") if isinstance(body, dict) else None
        return {"logs": rows if isinstance(rows, list) else []}

    async def diagnostic_pool(self) -> Dict[str, Any]:
        body = await self._api("GET", "/status", required=False)
        rows = body.get("accounts") if isinstance(body, dict) else None
        return {"accounts": rows if isinstance(rows, list) else [],
                "scope": "engine_account_list"}

    # ---------------------------------------------------------------- 写入
    async def checkin(self) -> Dict[str, Any]:
        """签到 / 新手福利领取（上游自己做并发与去重，qtg 只转发一次）。

        上游返回 `{ok, message, results:[{uid, ok, credits, message}]}`；
        它的语义是「每个账号一次领取」，没有「今日已签」这个状态码，
        所以 qtg 侧只按 `ok` 二分：成功计入 claimed，失败原样带原因。
        """
        try:
            body = await self._api("POST", "/admin/api/checkin", json_body={},
                                   retry=False, required=False)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "unsupported": False, "results": [],
                    "message": f"调用上游签到接口失败：{_text(exc, 200)}",
                    "total": 0, "succeeded": 0, "already": 0, "failed": 0}
        if not isinstance(body, dict):
            return {"ok": False, "unsupported": False, "results": [],
                    "message": "上游签到接口没有返回可解析结果（契约不符，qtg 不猜）",
                    "total": 0, "succeeded": 0, "already": 0, "failed": 0}
        results: List[Dict[str, Any]] = []
        for item in (body.get("results") or []):
            if not isinstance(item, dict):
                continue
            ok = item.get("ok") is True
            results.append({
                "uid": _text(item.get("uid"), 128),
                "name": _text(item.get("uid"), 128),
                "ok": ok,
                "status": "claimed" if ok else "fail",
                "message": _text(item.get("message")),
                "reward": item.get("credits"),
                "retryable": False,
            })
        claimed = len([r for r in results if r["ok"]])
        failed = len(results) - claimed
        return {
            "ok": failed == 0 and bool(results),
            "unsupported": False,
            "results": results,
            "message": _text(body.get("message")) or (
                f"签到完成：成功 {claimed} 个，失败 {failed} 个"),
            "total": len(results), "succeeded": claimed, "already": 0,
            "failed": failed, "source": "upstream",
            "checked_at": int(time.time()),
        }

    async def refresh_account(self, uid: str = "") -> Dict[str, Any]:
        """「刷新」= 让上游做一次 token 续期 + 会话保活（`keepalive`）。

        不传 uid 时上游对全池执行；传了就只对这个号。
        """
        payload: Dict[str, Any] = {}
        if uid:
            payload["uid"] = _safe_uid(uid)
        body = await self._api("POST", "/admin/api/keepalive", json_body=payload,
                               retry=False, required=False)
        if not isinstance(body, dict):
            return {"ok": False, "error": "上游保活接口没有返回可解析结果"}
        return {"ok": body.get("ok") is not False,
                "message": _text(body.get("message")), "data": body}

    async def reload_accounts(self) -> Dict[str, Any]:
        body = await self._api("POST", "/admin/api/reload", json_body={},
                               retry=False, required=False)
        return {"ok": isinstance(body, dict) and body.get("ok") is not False,
                "message": _text((body or {}).get("message"))}

    async def set_account(self, uid: str, enabled: bool) -> Dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        account = _safe_uid(uid)
        path = ("/admin/api/accounts/enable" if enabled
                else "/admin/api/accounts/disable")
        body = await self._api("POST", path, json_body={"uid": account},
                               retry=False, required=False)
        if not isinstance(body, dict):
            return {"ok": False, "error": "上游没有应答启停请求"}
        if body.get("ok") is False:
            return {"ok": False, "error": _text(body.get("message")) or "上游拒绝了该操作"}
        return {"ok": True, "message": _text(body.get("message"))}

    async def delete_accounts(self, uids: List[str]) -> Dict[str, Any]:
        """上游只有单账号删除端点，这里逐个删并如实汇总。

        **不并发**：删除有落盘副作用，逐个来才能把「哪个失败」对上号。
        """
        succeeded: List[str] = []
        errors: List[Dict[str, Any]] = []
        for uid in uids or []:
            try:
                account = _safe_uid(uid)
            except ValueError as exc:
                errors.append({"id": _text(uid, 64), "message": str(exc)})
                continue
            body = await self._api("POST", "/admin/api/accounts/delete",
                                   json_body={"uid": account}, retry=False,
                                   required=False)
            if isinstance(body, dict) and body.get("ok") is not False:
                succeeded.append(account)
            else:
                errors.append({"id": account,
                               "message": _text((body or {}).get("message")) or "上游没有应答删除请求"})
        return {"succeeded": succeeded, "errors": errors}

    async def add_account(self, name: str, jwt: str) -> Dict[str, Any]:
        return {"ok": False,
                "error": "CodeArts 账号没有可粘贴的 token：请用「授权登录」发起 OAuth，"
                         "或在上游面板完成登录"}

    async def save_keys(self, keys: List[Dict[str, Any]],
                        auth_disabled: Optional[bool] = None) -> Dict[str, Any]:
        return {"ok": False,
                "error": "CodeArts 的 API Key 在它自己的面板维护（qtg 只读展示）"}

    # ---------------------------------------------------------------- 授权
    async def oauth_start(self, realm: str = "cn") -> Dict[str, Any]:
        """发起 OAuth：返回 `{authUrl, state}`，`state` 就是上游 session_id。"""
        body = await self._api("POST", "/admin/api/oauth/start", json_body={},
                               retry=False, required=False)
        if not isinstance(body, dict) or not body.get("auth_url"):
            raise UpstreamError(
                _text((body or {}).get("message")) or "CodeArts 上游未能创建授权会话")
        return {"authUrl": body["auth_url"], "state": _text(body.get("session_id"), 128)}

    async def oauth_poll(self, state: str) -> Dict[str, Any]:
        """轮询授权结果。

        上游状态 → qtg 契约：
          pending/continue → pending（用户还没点完，或还要再过一个华为页面）
          done             → ok + account
          error            → error（原因原样带出，不当成功）
        """
        body = await self._api("POST", "/admin/api/oauth/poll",
                               json_body={"session_id": state}, required=False)
        if not isinstance(body, dict):
            return {"status": "pending", "message": "上游没有返回可解析的授权状态"}
        status = _text(body.get("status"), 32)
        if status == "done":
            account = body.get("account") if isinstance(body.get("account"), dict) else {}
            return {"status": "ok",
                    "account": {"uid": _text(account.get("uid"), 128),
                                "nickname": _text(account.get("nickname"), 64)}}
        if status == "error":
            return {"status": "error", "message": _text(body.get("message"))}
        return {"status": "pending", "message": _text(body.get("message"))}

    async def oauth_login_url(self) -> Dict[str, Any]:
        """兼容「浏览器回跳」形态：直接给上游授权链接，状态由 poll 跟踪。

        回调落在 operator 自己的机器上（上游要求 127.0.0.1 回调），所以这里
        只承诺给链接，不承诺本进程能收到 code。
        """
        out = await self.oauth_start("cn")
        return {"ok": True, "url": out["authUrl"], "state": out["state"]}

    async def oauth_import_callback(self, session_id: str,
                                    callback_url: str) -> Dict[str, Any]:
        """把浏览器里那条 `127.0.0.1:7866/oauth/callback?...` 交回上游。

        远端部署时浏览器够不到容器回环端口，这是官方给的补救入口：
        上游校验端口/会话后自己完成换码。
        """
        body = await self._api("POST", "/admin/api/oauth/import-callback",
                               json_body={"session_id": session_id,
                                          "callback_url": callback_url},
                               retry=False, required=False)
        if not isinstance(body, dict):
            return {"ok": False, "status": "error",
                    "message": "上游没有返回可解析结果"}
        return {"ok": body.get("ok") is not False,
                "status": _text(body.get("status"), 32),
                "message": _text(body.get("message")),
                "next_url": _text(body.get("next_url"), 2048),
                "account": body.get("account") if isinstance(body.get("account"), dict) else {}}

    async def oauth_finish(self, callback_url: str, name: str = "") -> Dict[str, Any]:
        return {"ok": False,
                "error": "CodeArts 授权请用轮询方式：发起后等待上游确认，"
                         "不要粘贴回调地址"}
