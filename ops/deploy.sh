#!/bin/bash
# ============================================================
# zhihui-gateway 部署脚本
#   用法：sudo ./deploy.sh [--frontend|--backend|--all] [--dry-run]
#         sudo ./deploy.sh --rollback-to <备份目录>
#   设计：备份（代码 + 数据库快照）→ 构建前端 → 同步后端 → 切换前端 → 重启
#         → 健康检查 → 失败自动回滚
#
#   2026-12-12 修订（起因见 docs/report 的全链路审阅）：
#     · --all 先构建前端再动后端：原先先后端后前端，前端构建失败时后端已是新版、
#       进程还是旧版且不回滚，下次任何原因重启都会悄悄切到没经过健康检查的后端；
#     · rsync 用 -rlptD 而不是 -a，同步后 chown root：-a 含 -o -g，会把源端属主
#       （普通用户）带进生产目录，而服务以 root 运行；
#     · 后端部署前留一份 manager.db 一致性快照并做语法检查；回滚不处理表结构迁移，
#       这份快照是最后的还原点；
#     · 健康检查加 /readyz（与部署前对比）并观察 6 秒防崩溃循环误判；回滚后同样校验；
#     · --rollback-to 尊重 --dry-run，漏参数直接拒绝（原先会按 --all 做一次完整部署）。
# ============================================================
set -uo pipefail

PROD=/opt/workbuddy-manager
SRC=/home/opsagent/zhihui-src
STAMP=$(date +%Y%m%d%H%M%S)
SERVICE=workbuddy-web
HEALTH_URL=http://127.0.0.1:7864/
# 项目自带的就绪判定：数据库可写 + 账本通道健康 + 未在排空（不就绪回 503）。
READY_URL=http://127.0.0.1:7864/readyz

# ── 路径白名单：所有含 rm -rf / rsync --delete 的目标必须落在此白名单内 ──
# 三道防线（针对 --rollback-to 这类可传入的参数）：
#   1. 拒绝空值、路径穿越（..）、空白与控制字符
#   2. 解析为绝对规范路径（realpath -m，允许尚不存在）
#   3. 规范路径必须落在固定前缀下，且深度/字符集受限
assert_safe_path() {
  local p="$1"

  [ -n "$p" ] || { echo "!! 路径为空，拒绝操作" >&2; exit 1; }

  # 防线 1：禁止穿越与元字符
  case "$p" in
    *..*)        echo "!! 路径含 '..'，拒绝: $p" >&2; exit 1 ;;
    *[[:space:]]*) echo "!! 路径含空白字符，拒绝: $p" >&2; exit 1 ;;
    *[\$\`\'\"\;\&\|\<\>]*) echo "!! 路径含 shell 元字符，拒绝: $p" >&2; exit 1 ;;
  esac

  # 防线 2：规范化（-m 允许目标不存在）
  local real
  real=$(realpath -m -- "$p" 2>/dev/null) || { echo "!! 路径无法解析: $p" >&2; exit 1; }

  # 防线 3：规范路径必须精确匹配固定形态
  case "$real" in
    /opt/workbuddy-manager/server|\
    /opt/workbuddy-manager/web/out|\
    /home/opsagent/zhihui-src/server|\
    /home/opsagent/zhihui-src/web/out)
      ;;
    /opt/workbuddy-manager/backup-deploy-*)
      # 备份目录只允许「前缀 + 14 位时间戳」这一种形态
      local base="${real##*/}"
      [[ "$base" =~ ^backup-deploy-[0-9]{14}$ ]] || {
        echo "!! 备份目录名不合规，拒绝: $base" >&2; exit 1; }
      ;;
    *)
      echo "!! 路径不在白名单内，拒绝操作: $real" >&2
      exit 1
      ;;
  esac
}

MODE=all
DRY=0
ROLLBACK_TO=""
while [ $# -gt 0 ]; do
  case "$1" in
    --frontend)    MODE=frontend ;;
    --backend)     MODE=backend ;;
    --all)         MODE=all ;;
    --dry-run)     DRY=1 ;;
    --rollback-to)
      # 漏参数必须拒绝：空值会跳过下面的回滚分支，按默认的 --all 做一次完整部署
      shift
      case "${1:-}" in
        ''|--*) echo "!! --rollback-to 需要一个备份目录参数" >&2; exit 2 ;;
      esac
      ROLLBACK_TO="$1" ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
  shift
done

log()  { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { printf '\n!! %s\n' "$*" >&2; exit 1; }
probe() { curl -sS -m 5 -o /dev/null -w '%{http_code}' "$1" 2>/dev/null || echo 000; }

# SQLite 在线备份（WAL 模式下直接 cp 会丢掉 -wal 里未合并的写入）。
# 用服务自己的 venv，保证 SQLite 版本一致；源库只读打开，不碰生产数据。
# 这个函数在「任何生产改动之前」调用，所以失败就直接中止——此时什么都没动。
snapshot_db() {
  local src="$1" dst="$2"
  # umask 077：快照里有密钥哈希与口令哈希，从落盘那一刻起就只许 root 读
  ( umask 077
    "$PROD/venv/bin/python" - "$src" "$dst" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
  ) || return 1
  sudo chown root:root "$dst" && sudo chmod 600 "$dst"
}

# 重启并确认健康。判据是「首页 200 且 /readyz 不比部署前差」，通过后再看 6 秒：
# 崩溃循环时 systemd 每 3 秒拉起一次，单次 200 可能只是巧合。
restart_and_check() {
  log "重启 $SERVICE"
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] systemctl restart $SERVICE"
    return 0
  fi
  sudo systemctl restart "$SERVICE" || fail "重启失败"
  local restarts i code ready
  restarts=$(systemctl show "$SERVICE" -p NRestarts --value)
  for i in $(seq 1 15); do
    sleep 2
    code=$(probe "$HEALTH_URL")
    ready=$(probe "$READY_URL")
    if [ "$code" = "200" ] && { [ "$BASE_READY" != "200" ] || [ "$ready" = "200" ]; }; then
      sleep 6
      if [ "$(systemctl is-active "$SERVICE" 2>/dev/null)" = "active" ] \
         && [ "$(systemctl show "$SERVICE" -p NRestarts --value)" = "$restarts" ] \
         && [ "$(probe "$HEALTH_URL")" = "200" ]; then
        log "健康检查通过（第 ${i} 次探测：首页 200，readyz ${ready}，观察 6 秒无重启）"
        return 0
      fi
      log "  观察期内服务重启过或再次探测失败，继续等待"
    fi
  done
  log "  !! 健康检查未通过：首页 ${code}，readyz ${ready}"
  return 1
}

[ -d "$PROD" ] || fail "生产目录不存在: $PROD"
[ -f "$PROD/.git/HEAD" ] || fail "生产目录未纳入 git（应先完成基线）"

# 源码路径同样纳入白名单校验（防变量被意外改写）
assert_safe_path "$SRC/server"

# 部署前的就绪状态。部署前就不就绪的话，部署后也不拿 /readyz 当失败——
# 那是既有问题，不该由这次部署背。
BASE_READY=$(probe "$READY_URL")

# ── 回滚专用路径（只接受 backup-deploy-* 目录）────────────────
if [ -n "$ROLLBACK_TO" ]; then
  assert_safe_path "$ROLLBACK_TO"
  [ -d "$ROLLBACK_TO" ] || fail "备份目录不存在: $ROLLBACK_TO"
  if [ "$DRY" -eq 1 ]; then
    log "模式=回滚  干跑=1"
    echo "  [dry-run] 将从 $ROLLBACK_TO 恢复 server/ 与 web/out 并重启 $SERVICE（未做任何改动）"
    log "干跑结束（未做任何改动）"
    exit 0
  fi
  log "从 $ROLLBACK_TO 回滚"
  if [ -d "$ROLLBACK_TO/server" ]; then
    sudo rsync -rlptD --delete --exclude='__pycache__' "$ROLLBACK_TO/server/" "$PROD/server/" \
      || fail "后端回滚失败"
    sudo chown -R root:root "$PROD/server" || fail "修正后端属主失败"
    log "  后端已恢复"
  fi
  if [ -d "$ROLLBACK_TO/out" ]; then
    sudo rm -rf "$PROD/web/out"
    sudo cp -a "$ROLLBACK_TO/out" "$PROD/web/out" || fail "前端回滚失败"
    sudo chown -R root:root "$PROD/web/out" || fail "修正前端属主失败"
    log "  前端已恢复"
  fi
  if [ -f "$ROLLBACK_TO/manager.db" ]; then
    log "  注意：数据库没有自动还原（自动还原会丢掉这次部署之后新写入的数据）。"
    log "        若这次部署改过表结构，需要手动还原 $ROLLBACK_TO/manager.db"
  fi
  if restart_and_check; then
    log "回滚完成且健康检查通过"
    exit 0
  fi
  fail "回滚后健康检查仍未通过，需要人工介入（备份仍在 $ROLLBACK_TO）"
fi

BACKUP_DIR="$PROD/backup-deploy-$STAMP"
assert_safe_path "$BACKUP_DIR"

# ── 0. 前置校验 ──────────────────────────────────────────────
log "模式=$MODE  干跑=$DRY"
[ -d "$SRC" ] || fail "源码目录不存在: $SRC"

AVAIL=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
log "可用内存 ${AVAIL}MB"
[ "$AVAIL" -ge 500 ] || fail "可用内存不足 500MB，构建可能 OOM；稍后重试"

# ── 1. 备份 ──────────────────────────────────────────────────
log "备份到 $BACKUP_DIR"
if [ "$DRY" -eq 0 ]; then
  sudo mkdir -p "$BACKUP_DIR" || fail "创建备份目录失败"
  case "$MODE" in
    backend|all) sudo cp -a "$PROD/server" "$BACKUP_DIR/server" || fail "备份后端失败" ;;
  esac
  case "$MODE" in
    frontend|all) sudo cp -a "$PROD/web/out" "$BACKUP_DIR/out" || fail "备份前端失败" ;;
  esac
  ( cd "$PROD" && sudo git rev-parse HEAD ) > "$BACKUP_DIR/commit.txt" 2>/dev/null
  # 这次部署对应的源码：仓库 HEAD + 工作区状态。部署的是工作区而不是某个提交，
  # 没有这份记录就回答不了「线上是哪一版」（commit.txt 记的是生产仓库部署前的 HEAD）。
  ( cd "$SRC" && { sudo -u opsagent git rev-parse HEAD
                   sudo -u opsagent git status --porcelain -- server web 2>/dev/null | head -40; } ) \
    > "$BACKUP_DIR/source.txt" 2>/dev/null
  # 数据库一致性快照，只在后端会变的时候需要（新后端启动时可能迁移表结构）。
  # 回滚只把旧代码放回去：旧代码面对新表结构会跑不对，而统计冻结时健康检查照样 200。
  # 这份快照是最后的还原点。此时还没动生产，失败就直接中止。
  case "$MODE" in
    backend|all)
      if [ -f "$PROD/data/manager.db" ]; then
        snapshot_db "$PROD/data/manager.db" "$BACKUP_DIR/manager.db" \
          || fail "数据库快照失败（未动生产）"
        log "  数据库快照: $(du -h "$BACKUP_DIR/manager.db" | cut -f1)"
      fi ;;
  esac
  log "备份完成: $(sudo du -sh "$BACKUP_DIR" | cut -f1)"
fi

# ── 2. 拉取源码 ──────────────────────────────────────────────
# 注意：这里只 fetch、不 checkout —— 部署的是 SRC 的**工作区**，不是某个提交。
# 仓库与远端之间是否一致，看收尾时打印的「未推送提交数」。
log "同步源码仓库的远端引用"
if [ "$DRY" -eq 0 ]; then
  ( cd "$SRC" && sudo -u opsagent git fetch --quiet && sudo -u opsagent git log --oneline -1 ) || fail "git fetch 失败"
fi

# ── 3. 后端部署（Python 源码，直接生效）──────────────────────
deploy_backend() {
  log "同步后端 server/"
  assert_safe_path "$PROD/server"
  if [ -n "$(cd "$SRC" && sudo -u opsagent git status --porcelain -- server 2>/dev/null | head -1)" ]; then
    log "  注意：源码仓库 server/ 有未提交的改动，这次部署的是工作区内容"
  fi
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] 语法检查 + rsync $SRC/server/ -> $PROD/server/（排除 pycache）"
    return 0
  fi
  # 先用线上那个解释器把每个文件编译一遍（只编译不落盘）。健康检查只看 HTTP，
  # 一个 SyntaxError 要等到有人访问那条路由才会暴露。
  "$PROD/venv/bin/python" - "$SRC/server" <<'PY' || fail "后端语法检查失败（未动生产）"
import pathlib, sys
bad = 0
for path in sorted(pathlib.Path(sys.argv[1]).rglob('*.py')):
    if '__pycache__' in path.parts:
        continue
    try:
        compile(path.read_text(encoding='utf-8'), str(path), 'exec')
    except (SyntaxError, UnicodeDecodeError) as exc:
        print(f'  !! {path.relative_to(sys.argv[1])}: {exc}')
        bad += 1
print(f'  语法检查未通过：{bad} 个文件' if bad else '  语法检查通过')
sys.exit(1 if bad else 0)
PY
  # -rlptD 而不是 -a：-a 含 -o -g，会把源端属主带进生产目录，于是以 root 运行的
  # 服务代码归一个普通用户所有。不带 -o -g 时新文件归执行者（root）；
  # 存量文件的属主由下面的 chown 收敛。
  sudo rsync -rlptD --delete --exclude='__pycache__' --exclude='*.pyc' \
    "$SRC/server/" "$PROD/server/" || fail "rsync 后端失败"
  sudo chown -R root:root "$PROD/server" || fail "修正后端属主失败"
  log "后端文件已同步"
}

# ── 4. 前端：构建与切换分两步 ────────────────────────────────
# 构建只在源码目录里产出，不动生产；--all 模式先构建、成功后才动后端。
build_frontend() {
  log "构建前端（约 90 秒，堆上限 1024MB）"
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] cd $SRC/web && npm run build:export"
    return 0
  fi
  ( cd "$SRC/web" && \
    NEXT_TELEMETRY_DISABLED=1 NODE_OPTIONS="--max-old-space-size=1024" \
    npm run build:export ) || fail "前端构建失败（未动生产）"

  [ -f "$SRC/web/out/index.html" ] || fail "构建产物缺 index.html"
  log "构建完成：$(find "$SRC/web/out" -type f | wc -l) 个文件"
}

publish_frontend() {
  assert_safe_path "$PROD/web/out"
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] 切换 $PROD/web/out"
    return 0
  fi
  sudo rm -rf "$PROD/web/out.new"
  sudo cp -a "$SRC/web/out" "$PROD/web/out.new" || fail "复制产物失败"
  # 静态页面由服务直接下发给浏览器，归 root（cp -a 会保留源端属主）
  sudo chown -R root:root "$PROD/web/out.new" || fail "修正产物属主失败"
  sudo mv "$PROD/web/out" "$PROD/web/out.old-$STAMP" || fail "旧产物改名失败"
  sudo mv "$PROD/web/out.new" "$PROD/web/out" || fail "新产物启用失败"
  log "已切换，旧产物保留为 out.old-$STAMP"
}

deploy_frontend() {
  build_frontend
  publish_frontend
}

rollback() {
  log "★ 开始回滚"
  assert_safe_path "$PROD/server"
  assert_safe_path "$PROD/web/out"
  if [ -d "$BACKUP_DIR/server" ]; then
    if sudo rsync -rlptD --delete --exclude='__pycache__' "$BACKUP_DIR/server/" "$PROD/server/" \
       && sudo chown -R root:root "$PROD/server"; then
      log "  后端已恢复"
    else
      log "  !! 后端恢复失败，生产目录可能处于新旧混合状态"
    fi
  fi
  if [ -d "$BACKUP_DIR/out" ]; then
    sudo rm -rf "$PROD/web/out"
    if sudo cp -a "$BACKUP_DIR/out" "$PROD/web/out" && sudo chown -R root:root "$PROD/web/out"; then
      log "  前端已恢复"
    else
      log "  !! 前端恢复失败"
    fi
  fi
  if [ -f "$BACKUP_DIR/manager.db" ]; then
    log "  注意：数据库没有自动还原（自动还原会丢掉这次部署之后新写入的数据）。"
    log "        若这次部署改过表结构，需要手动还原 $BACKUP_DIR/manager.db"
  fi
  if restart_and_check; then
    return 0
  fi
  return 1
}

# ── 主流程 ───────────────────────────────────────────────────
case "$MODE" in
  backend)  deploy_backend ;;
  frontend) deploy_frontend ;;
  # all：先把前端构建出来（只在源码目录里产出，不动生产），构建成功才动后端。
  all)      build_frontend; deploy_backend; publish_frontend ;;
esac

if [ "$DRY" -eq 1 ]; then
  log "干跑结束（未做任何改动）"
  exit 0
fi

if ! restart_and_check; then
  if rollback; then
    fail "部署后健康检查失败，已回滚到部署前的代码"
  fi
  fail "部署后健康检查失败，且回滚后仍未通过健康检查——需要人工介入（备份在 $BACKUP_DIR）"
fi

log "部署成功"
echo "  备份: $BACKUP_DIR"
echo "  部署的源码: $(head -1 "$BACKUP_DIR/source.txt" 2>/dev/null | cut -c1-12)（其后是工作区未提交项，见 source.txt）"
echo "  生产仓库 HEAD: $(cd "$PROD" && sudo git rev-parse --short HEAD 2>/dev/null)（同步后未提交，见 AGENTS.md 的约定）"
echo "  未推送提交数: $(cd "$SRC" && sudo -u opsagent git rev-list --count @{u}..HEAD 2>/dev/null || echo '?')"
echo "  手动回滚: sudo $0 --rollback-to $BACKUP_DIR"
echo "  提示: backup-deploy-* 与 web/out.old-* 不会自动清理，每个约 10~30MB（含数据库快照）"
