#!/usr/bin/env bash
# 本地 ETF_DATA <-> 香港 VPS 同步脚本
# 用法：
#   ./scripts/deploy_hk.sh code      # 只同步代码/文档并重启服务（不动数据库）
#   ./scripts/deploy_hk.sh db        # 本地数据库推到 VPS（会覆盖 VPS 当前库）
#   ./scripts/deploy_hk.sh all       # 先同步代码，再推数据库
#   ./scripts/deploy_hk.sh pull-db   # 把 VPS 当前数据库拉回本地（保留 VPS 端新分类结果）
#   ./scripts/deploy_hk.sh status    # 查看服务与页面健康状态

set -euo pipefail

REMOTE="root@47.83.22.107"
REMOTE_DIR="/opt/etf-data"
SERVICE="etf-data"
LOCAL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PUBLIC_HEALTH="http://47.83.22.107/health"

usage() {
  sed -n '2,12p' "$0"
  exit 1
}

require_local() {
  [[ -f "$LOCAL_DIR/web/server.py" && -f "$LOCAL_DIR/data/etfs.sqlite" ]] || {
    echo "找不到 $LOCAL_DIR 下的项目文件"; exit 1;
  }
}

sync_code() {
  echo "[1/3] 上传代码与文档（保留 VPS 上的 classifier/.env 和数据库）..."
  cd "$LOCAL_DIR"
  COPYFILE_DISABLE=1 tar czf - \
    --exclude='./data' \
    --exclude='./.git' \
    --exclude='./classifier/.env' \
    --exclude='./classifier/cache' \
    --exclude='./classifier/results' \
    --exclude='./classifier/evidence' \
    --exclude='__pycache__' \
    --exclude='.DS_Store' \
    . | ssh "$REMOTE" "mkdir -p '$REMOTE_DIR' && tar --no-same-owner --warning=no-unknown-keyword -xzf - -C '$REMOTE_DIR' && find '$REMOTE_DIR' -name '._*' -delete"

  echo "[2/3] 同步分类器依赖并重启服务..."
  ssh "$REMOTE" "cd '$REMOTE_DIR' && .venv/bin/pip install -q -r classifier/requirements.txt && systemctl restart '$SERVICE'"

  echo "[3/3] 健康检查..."
  sleep 1
  ssh "$REMOTE" "systemctl is-active '$SERVICE' && curl -fsS -m 8 http://127.0.0.1:8765/health >/dev/null"
  curl -fsS -m 10 "$PUBLIC_HEALTH" >/dev/null
  echo "代码同步完成：$PUBLIC_HEALTH 正常"
}

push_db() {
  require_local
  echo "[1/3] 压缩上传本地数据库到 VPS 临时文件..."
  gzip -c "$LOCAL_DIR/data/etfs.sqlite" | ssh "$REMOTE" "mkdir -p '$REMOTE_DIR/data' && cat > '$REMOTE_DIR/data/etfs.sqlite.sync.gz'"

  echo "[2/3] 校验并替换 VPS 数据库（先留临时备份）..."
  ssh "$REMOTE" "set -e
    cd '$REMOTE_DIR'
    gzip -t data/etfs.sqlite.sync.gz
    gzip -dc data/etfs.sqlite.sync.gz > data/etfs.sqlite.sync.tmp
    cp -a data/etfs.sqlite /tmp/etfs.sqlite.before_sync
    systemctl stop '$SERVICE' || true
    mv data/etfs.sqlite.sync.tmp data/etfs.sqlite
    rm -f data/etfs.sqlite.sync.gz
    systemctl start '$SERVICE'
  "

  echo "[3/3] 健康检查（失败时备份在 VPS /tmp/etfs.sqlite.before_sync）..."
  sleep 1
  if ssh "$REMOTE" "systemctl is-active '$SERVICE' >/dev/null && curl -fsS -m 8 http://127.0.0.1:8765/health >/dev/null" && curl -fsS -m 10 "$PUBLIC_HEALTH" >/dev/null; then
    ssh "$REMOTE" "rm -f /tmp/etfs.sqlite.before_sync"
    echo "数据库同步完成：$PUBLIC_HEALTH 正常"
  else
    echo "同步后健康检查失败，请登录 VPS 查看 journalctl -u '$SERVICE' 与 /tmp/etfs.sqlite.before_sync"
    exit 1
  fi
}

pull_db() {
  require_local
  echo "[1/3] 从 VPS 在线备份并下载数据库..."
  local tmp="$LOCAL_DIR/data/etfs.sqlite.pull.tmp"
  ssh "$REMOTE" "set -e
    cd '$REMOTE_DIR'
    .venv/bin/python -c \"import sqlite3; s=sqlite3.connect('data/etfs.sqlite'); d=sqlite3.connect('/tmp/etfs_pull.sqlite'); s.backup(d); d.close(); s.close()\"
    gzip -c /tmp/etfs_pull.sqlite
    rm -f /tmp/etfs_pull.sqlite
  " | gzip -dc > "$tmp"

  echo "[2/3] 校验并替换本地数据库..."
  python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('pragma integrity_check').fetchone()[0])" "$tmp" | grep -qx ok
  cp -a "$LOCAL_DIR/data/etfs.sqlite" "/tmp/etfs.sqlite.local.before_pull"
  mv "$tmp" "$LOCAL_DIR/data/etfs.sqlite"
  rm -f /tmp/etfs.sqlite.local.before_pull

  echo "[3/3] 完成：本地 data/etfs.sqlite 已更新为 VPS 当前数据"
}

status() {
  echo "--- systemd ---"
  ssh "$REMOTE" "systemctl status '$SERVICE' --no-pager -l | head -8"
  echo "--- local health ---"
  ssh "$REMOTE" "curl -fsS -m 8 http://127.0.0.1:8765/health" && echo
  echo "--- public health ---"
  curl -fsS -m 10 "$PUBLIC_HEALTH" && echo
  echo "--- public AGG ---"
  curl -fsS -m 10 -o /dev/null -w "HTTP %{http_code}\n" "http://47.83.22.107/?ticker=AGG"
}

case "${1:-}" in
  code) sync_code ;;
  db) push_db ;;
  all) sync_code; push_db ;;
  pull-db) pull_db ;;
  status) status ;;
  *) usage ;;
esac
