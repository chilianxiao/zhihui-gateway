#!/bin/bash
# ============================================================
# zhihui-gateway 部署脚本
#   用法：sudo ./deploy.sh [--frontend|--backend|--all] [--dry-run]
#         sudo ./deploy.sh --rollback-to <备份目录>
#   设计：备份 → 构建 → 原子替换 → 重启 → 健康检查 → 失败自动回滚
# ============================================================
set -uo pipefail

PROD=/opt/workbuddy-manager
SRC=/home/opsagent/zhihui-src
STAMP=$(date +%Y%m%d%H%M%S)
SERVICE=workbuddy-web
HEALTH_URL=http://127.0.0.1:7864/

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
    --rollback-to) shift; ROLLBACK_TO="${1:-}" ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
  shift
done

log()  { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { printf '\n!! %s\n' "$*" >&2; exit 1; }

[ -d "$PROD" ] || fail "生产目录不存在: $PROD"
[ -f "$PROD/.git/HEAD" ] || fail "生产目录未纳入 git（应先完成基线）"

# 源码路径同样纳入白名单校验（防变量被意外改写）
assert_safe_path "$SRC/server"

# ── 回滚专用路径（只接受 backup-deploy-* 目录）────────────────
if [ -n "$ROLLBACK_TO" ]; then
  assert_safe_path "$ROLLBACK_TO"
  [ -d "$ROLLBACK_TO" ] || fail "备份目录不存在: $ROLLBACK_TO"
  log "从 $ROLLBACK_TO 回滚"
  if [ -d "$ROLLBACK_TO/server" ]; then
    sudo rsync -a --delete --exclude='__pycache__' "$ROLLBACK_TO/server/" "$PROD/server/" \
      || fail "后端回滚失败"
    log "  后端已恢复"
  fi
  if [ -d "$ROLLBACK_TO/out" ]; then
    sudo rm -rf "$PROD/web/out"
    sudo cp -a "$ROLLBACK_TO/out" "$PROD/web/out" || fail "前端回滚失败"
    log "  前端已恢复"
  fi
  sudo systemctl restart "$SERVICE"
  sleep 3
  log "回滚完成，健康: HTTP $(curl -sS -m 5 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || echo 000)"
  exit 0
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
  log "备份完成: $(sudo du -sh "$BACKUP_DIR" | cut -f1)"
fi

# ── 2. 拉取源码 ──────────────────────────────────────────────
log "拉取源码最新提交"
if [ "$DRY" -eq 0 ]; then
  ( cd "$SRC" && git fetch --quiet && git log --oneline -1 ) || fail "git fetch 失败"
fi

# ── 3. 后端部署（Python 源码，直接生效）──────────────────────
deploy_backend() {
  log "同步后端 server/"
  assert_safe_path "$PROD/server"
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] rsync $SRC/server/ -> $PROD/server/（排除 pycache）"
    return 0
  fi
  sudo rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' \
    "$SRC/server/" "$PROD/server/" || fail "rsync 后端失败"
  log "后端文件已同步"
}

# ── 4. 前端构建与替换 ────────────────────────────────────────
deploy_frontend() {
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

  assert_safe_path "$PROD/web/out"
  sudo rm -rf "$PROD/web/out.new"
  sudo cp -a "$SRC/web/out" "$PROD/web/out.new" || fail "复制产物失败"
  sudo mv "$PROD/web/out" "$PROD/web/out.old-$STAMP" || fail "旧产物改名失败"
  sudo mv "$PROD/web/out.new" "$PROD/web/out" || fail "新产物启用失败"
  log "已切换，旧产物保留为 out.old-$STAMP"
}

restart_and_check() {
  log "重启 $SERVICE"
  if [ "$DRY" -eq 1 ]; then
    echo "  [dry-run] systemctl restart $SERVICE"
    return 0
  fi
  sudo systemctl restart "$SERVICE" || fail "重启失败"
  local i code
  for i in $(seq 1 15); do
    sleep 2
    code=$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || echo 000)
    if [ "$code" = "200" ]; then
      log "健康检查通过（第 ${i} 次，HTTP 200）"
      return 0
    fi
  done
  return 1
}

rollback() {
  log "★ 开始回滚"
  assert_safe_path "$PROD/server"
  assert_safe_path "$PROD/web/out"
  if [ -d "$BACKUP_DIR/server" ]; then
    sudo rsync -a --delete --exclude='__pycache__' "$BACKUP_DIR/server/" "$PROD/server/" \
      && log "  后端已恢复"
  fi
  if [ -d "$BACKUP_DIR/out" ]; then
    sudo rm -rf "$PROD/web/out"
    sudo cp -a "$BACKUP_DIR/out" "$PROD/web/out" && log "  前端已恢复"
  fi
  sudo systemctl restart "$SERVICE"
  sleep 3
  log "回滚后健康: HTTP $(curl -sS -m 5 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || echo 000)"
}

# ── 主流程 ───────────────────────────────────────────────────
case "$MODE" in
  backend)  deploy_backend ;;
  frontend) deploy_frontend ;;
  all)      deploy_backend; deploy_frontend ;;
esac

if [ "$DRY" -eq 1 ]; then
  log "干跑结束（未做任何改动）"
  exit 0
fi

if ! restart_and_check; then
  rollback
  fail "部署后健康检查失败，已回滚"
fi

log "部署成功"
echo "  备份: $BACKUP_DIR"
echo "  当前 commit: $(cd "$PROD" && sudo git rev-parse --short HEAD 2>/dev/null)"
echo "  手动回滚: sudo $0 --rollback-to $BACKUP_DIR"
