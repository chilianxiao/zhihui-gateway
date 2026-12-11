# 智汇网关（zhihui-gateway）项目上下文

> 本文件由 ZCode 在每个新会话开始时自动加载。目的是让新会话**不必重新摸索**就能接手这个项目。
> 只记「不查就知道」的事实与坑，代码细节看具体文件。

---

## 一、这是什么

自建的 AI 模型网关，把多个上游平台的账号池聚合成 OpenAI 兼容接口：

```
客户端（ZCode / 各类 IDE）
    ↓  /v1/chat/completions · /v1/responses（Bearer sk-...）
管理端 zhihui-gateway（FastAPI + Next.js，本仓库）
    ↓  按平台路由 + 密钥校验 + 用量记账
    ├── workbuddy2api 容器   127.0.0.1:7863   WorkBuddy 账号池
    ├── zhihui-trae  容器   127.0.0.1:8080   Trae 账号池（aiwork 引擎，Rust）
    ├── codearts2api 容器   127.0.0.1:7866   CodeArts 账号池（Go，华为云码道）
    └── Qoder / buddy-ai                     同管理器内的其它池
```

**本仓库改的是管理端**（`server/` Python + `web/` Next.js）。aiwork（Trae 引擎）是**独立的 Rust 项目**，见第五节。

---

## 二、代码在哪（三条线，别搞混）

| 位置 | 是什么 | 关系 |
|---|---|---|
| `/opt/workbuddy-manager` | **生产目录**，服务从这里跑 | 已 git 化，基线 `99d8bb2`；不是从上游克隆的 |
| `/home/opsagent/zhihui-src` | **源码工作区**，git 克隆自上游 v1.6.33 | 改这里 → 推到 GitHub → 部署到生产 |
| GitHub `chilianxiao/zhihui-gateway` | 远程存档，公开 | 上游是 `daniei-chen/zhihui-gateway` |

**重要**：生产目录和源码目录是**两份独立的 git 仓库**。改生产不会自动同步到源码仓库，反之亦然。规范做法是**只改源码仓库，再用 `deploy.sh` 部署**。

```bash
# 源码仓库
cd /home/opsagent/zhihui-src
git remote -v
# origin → daniei-chen/zhihui-gateway（上游，只读参考）
# mine   → chilianxiao/zhihui-gateway（自己的）
# 当前分支：local-patches-trae-platform
```

---

## 三、服务与运维

```bash
# 管理端（systemd，非容器）
sudo systemctl status workbuddy-web
sudo systemctl restart workbuddy-web
sudo journalctl -u workbuddy-web -n 50

# 两个数据面容器
sudo docker ps
sudo docker logs --tail 50 zhihui-trae
```

| 服务 | 端口 | 备注 |
|---|---|---|
| 管理端 | 0.0.0.0:7864 | systemd `workbuddy-web`，静态页在 `web/out` |
| workbuddy2api | 127.0.0.1:7863 | 容器 |
| zhihui-trae (aiwork) | 127.0.0.1:8080 | 容器，管理令牌在 `engine/secrets/aiwork_admin_token` |
| codearts2api | 127.0.0.1:7866 | 容器 `codearts2api`，源码在 `/opt/codearts2api`，密钥在 `engine/secrets/codearts_upstream_key` |

**数据与凭据**（已 gitignore，绝不入库）：
- `data/manager.db` — 主库（请求日志、密钥、用量）
- `engine/secrets/` — aiwork admin token / api key / identity signing key / codearts 上游 key
- `engine/var/` — 运行时状态（qtg.db、各平台 `*_engine` 开关文件）
- `/opt/codearts2api/auths/` — CodeArts 账号凭证（DPoP 私钥 + refresh token），由 codearts2api 容器写入

---

## 四、本仓库相对上游改了什么

基线 `v1.6.33`（上游 commit `875c1fc`）。共 8 个提交：

| 提交 | 内容 |
|---|---|
| `9752354` | **Trae 平台恢复**：`platformpolicy.py` 置 `enabled=True`；`compat.py` 接 `account_delete`；`accountguard.py` 加 `enforce_batch_max` 开关 |
| `32dea48` | **密钥校验按平台取清单**：`keys.py` 的 `check_models` 新增 `platforms`，`_platform_known_ids()` 带 2 分钟缓存 |
| `edaa21a` | **导出写真实上下文窗口**：`trae2.py` 合并 `context_length_max`；`keyexport.py` 加 `bare` 参数 |
| `95f5822` | **Max Mode 注入**：新增 `server/traemax.py`（18 模型名单 + `inject()`）；`gateway.py`/`responses.py` 转发前注入 |
| `d0023e2` | **用量按平台拆分**：`usage_daily`/`usage_hourly` 加 `platform` 列进主键；`stats.py` 12 处查询过滤；`db.py` 加历史回填 |
| `8948d9d` | 前端 `ModelWhitelistInput` 支持 `platforms` |
| `77b2d42` | README 标注衍生来源、修正 clone 地址 |
| `2f7df36` | 移除上游 CI workflow（推送方 token 无 `workflow` scope） |

完整实现说明见 `/opt/workbuddy-manager/reapply-trae-patch.md`（22 节）。

---

## 五、aiwork（Trae 引擎）是独立项目

| 项 | 内容 |
|---|---|
| 源码 | `/home/opsagent/twa-run`（= 线上 1.6.5，commit `1d38903`）；`/home/opsagent/twa-src` 是上游最新版 |
| 上游 | `smart-open/TraeWorkAssistant`（MIT，Rust + Tauri） |
| 镜像 | `aiwork-server:traemax-patched`（本机构建，166MB） |
| 容器 | `zhihui-trae`，挂载 `/opt/trae-work/data:/app/data` |

**已改的两处**（详见补丁记录第 22 节）：
1. **1005 不再冻结全池**：新增 `ErrKind::ModelRestricted`，1005「模型不在套餐内」→ 不冷却账号、不换号、错误直传（原逻辑冷却 12 小时，一次 `glm-5.4` 调用即全池停摆，出过三次事故）
2. **Max Mode 名单 12 → 23**：`TRAE_MAX_MODE_REF` 补齐实测 probe=200 的模型

改法：改 Rust 源码 → 建镜像 → 换容器。回滚镜像 `ghcr.io/smart-open/traeworkassistant:1.6.5` 仍在本地。

### codearts2api（CodeArts 引擎）同样是独立项目，也已改两处

| 项 | 内容 |
|---|---|
| 源码 | `/opt/codearts2api/src`（上游 clone + 下面两处补丁） |
| 上游 | `HITZY2002/codearts2api`（MIT，Go） |
| 镜像 | `codearts2api:local`（本机构建） |
| 补丁记录 | `/opt/codearts2api/PATCHES.md` |

1. **摘掉后台模型可用性探测**：`StartAvailabilityProber` 每 15 分钟对全部模型发真实最小请求，实测 25 分钟烧光 50 积分（真实调用反而失败）；可用性交给真实请求自然回写
2. **积分耗尽单独归类**：`TM.00001050` 不再走 `NoteError`（不冷却账号），对外回 **429 `insufficient_quota`**，不再伪装成 `503 no_healthy_account`

改法：改 Go 源码 → `docker build -t codearts2api:local .` → 换容器（命令见 `PATCHES.md`）。

---

## 六、部署

```bash
sudo /home/opsagent/deploy.sh --all --dry-run   # 先干跑
sudo /home/opsagent/deploy.sh --backend         # 只后端（快，秒级）
sudo /home/opsagent/deploy.sh --frontend        # 只前端（约 90 秒）
sudo /home/opsagent/deploy.sh --all             # 全部
sudo /home/opsagent/deploy.sh --rollback-to /opt/workbuddy-manager/backup-deploy-YYYYMMDDHHMMSS
```

流程：备份 → 拉源码 → 构建 → 原子替换 → 重启 → 健康检查（30 秒内 HTTP 200）→ 失败自动回滚。
路径白名单已加固（拦截 `..`、元字符、非法备份目录名）。

**后端是 Python 源码直接生效**（`uvicorn server.main:app`），重启即加载。
**前端是静态导出**，必须构建后替换 `web/out`。

---

## 七、踩过的坑（省时间用）

### 构建与环境
- **`deb.debian.org` 国内不可达**：本机与服务器都出过 502/挂死。Dockerfile 与 apt 一律换 `mirrors.huaweicloud.com`（实测 1.9MB/s；阿里云仅 95KB/s）
- **服务器 2 核 / 1.7G**：`next build` 必须 `NODE_OPTIONS="--max-old-space-size=1024"`。**设 1400 反而被 OOM 杀掉**（V8 堆越大越容易触发系统 OOM killer），设 1024 才能过。构建约 90 秒
- **crates.io 慢**：Rust 构建走 rsproxy.cn 稀疏镜像

### 工具与钩子
- **Mimosa 钩子会拦「用 Bash 写源码」**：`scp`/`cp`/`mv`/`sed -i` 写 `server/` 类路径可能被拒。正确做法：用 Write/Edit 写到本机 → 再 `scp` 上传
- **Windows cmd 传嵌套引号极容易坏**：`ssh ... "for ...; do ... done"`、`$(...)`、`grep 'x'` 组合会被 cmd 吃掉引号。**一律写 `.sh` 文件 → `scp` → `ssh bash /tmp/x.sh`**
- **`gh auth token` 在服务器上取不到**（token 在本机 keyring）。传法：本机 `(gh auth token).Trim() | ssh host 'bash /tmp/push.sh'`，脚本内 `TOKEN=$(cat | tr -d '[:space:]')`

### Git / GitHub
- **推送含 `.github/workflows/` 必须有 `workflow` scope**，否则被拒。要么 `gh auth refresh -s workflow`，要么删掉那些文件
- **浅克隆推不出去**（`did not receive expected object`）：先 `git fetch --unshallow`
- **中文显示乱码**：Windows 控制台是 GBK，实际提交信息是好的。用 Node `Buffer.toString('utf8')` 复核，别信终端

### 业务逻辑（血泪教训）
- **Trae 的 1005 = 模型不在套餐内，不是账号额度耗尽**。实证：1005 后同账号其他模型照常 200。归为账号级冷却会冻全池
- **`usage_daily`/`usage_hourly` 原无 `platform` 列**，Trae 流量被算进 WorkBuddy。仪表盘两平台数字几乎相同就是这个原因
- **Trae 的 Max 档是请求级字段** `is_max_mode:true`，不是模型名后缀。`qwen3.8-max` 是真模型名，归一化时**不要剥 `-max`**
- **密钥白名单只认裸名**，不认 `-max` 后缀
- **CodeArts 的 OAuth 回调写死 `127.0.0.1:7866`**（华为 portal 只认回环回调）。在本地无浏览器的服务器上授权，必须先 `ssh -L 7866:127.0.0.1:7866 orca-ops` 建隧道，否则 portal 下发的 `secret/code` 永远送不到容器，轮询会一直 pending
- **codearts2api 必须监听 `:7866` 而不是 `127.0.0.1:7866`**：容器内绑回环时 `-p 127.0.0.1:7866:7866` 连不上（docker-proxy 打的是容器 IP），表现为 `curl: connection reset`
- **CodeArts 的 `expires_at` 是 2 小时滚动的 STS 令牌**，不是积分/套餐到期：不能拿来算 `days_left`，否则摘要的「即将过期」永远 ≥1、仪表盘天天飘红（已修，`map_codearts_account` 显式 `days_left=None`）
- **积分是按次真实消耗的**：单账号每日签到只给 50，探测/压测都能烧光。余额为 0 时调用回 429 `insufficient_quota`，**不是**账号故障（不要据此禁用/冷却）

---

## 八、约定

- **改代码只改源码仓库**（`/home/opsagent/zhihui-src`），然后部署。不要直接改生产目录——那正是本次重构要消除的历史包袱
- **提交前扫敏感信息**：`sk-*`、服务器 IP、`gho_*`、JWT。公开仓库已开启 secret scanning
- **生产目录改了要提交**：进 git 后 `cd /opt/workbuddy-manager && sudo git status` 能看到改动，别留未提交状态
- **文档落盘到** `/opt/workbuddy-manager/reapply-trae-patch.md`（服务器补丁记录，按小节追加）
