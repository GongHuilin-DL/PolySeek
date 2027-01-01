#!/usr/bin/env bash
# PolySeek 增量闭环巡检（Linux/macOS bash 版，与 scripts/sweep.bat 8 步逐节对应）
# 用法: bash scripts/sweep.sh [DATA_DIR] [NODE_ID] [SAMPLES_SUBDIR]
#  例: bash scripts/sweep.sh data-a node-A
#      bash scripts/sweep.sh data-b node-B
# 建议: 每 10 分钟由 cron / systemd timer 调用；watcher 可同时运行（WAL 并发安全）
# 中断: Ctrl+C / SIGTERM 由 app/core/graceful_exit.py 处理，退出码 130/143/145 原样透传
set -u

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export NO_ALBUMENTATIONS_UPDATE=1

DATA_DIR="${1:-data-a}"
NODE_ID="${2:-node-A}"
SUBDIR="${3:-samples}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || { echo "[FATAL] 无法进入项目根目录"; exit 1; }

# conda 环境：优先复用已激活的环境，否则按 conda base 激活
if ! python -c 'import sys; sys.exit(0)' >/dev/null 2>&1; then
  echo "[FATAL] python 不可用"; exit 1
fi
if [ -n "${CONDA_DEFAULT_ENV:-}" ]; then
  : # 已激活（由调用方负责）
else
  CONDA_BASE="$(conda info --base 2>/dev/null || true)"
  if [ -n "$CONDA_BASE" ] && [ -f "$CONDA_BASE/etc/profile.d/conda.sh" ]; then
    # shellcheck disable=SC1091
    source "$CONDA_BASE/etc/profile.d/conda.sh"
    conda activate animatediff || { echo "[FATAL] conda activate 失败"; exit 1; }
  fi
fi
PY=python
command -v "$PY" >/dev/null 2>&1 || PY=python3

export MS_NODE_ID="$NODE_ID"
export MS_DATA_DIR="$DATA_DIR"
export MS_EMBED_DEVICE=cpu
export VLM_PROVIDERS=ollama

SAMPLES="$DATA_DIR/$SUBDIR"
ANNOT="$DATA_DIR/annot"
CACHE="$ANNOT/vlm_cache.jsonl"
LOGDIR="$DATA_DIR/logs"
mkdir -p "$SAMPLES" "$ANNOT" "$LOGDIR"
LOG="$LOGDIR/sweep_$(date +%Y%m%d_%H%M%S).log"

log()  { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }
step() { echo "[$(date '+%T')] $1"; echo; echo "===== $1 =====" >> "$LOG"; }
# 中断退出码（130/143/145）终止后续步骤并原样透传，与 sweep.bat 的 :interrupt 同语义
guard() {
  rc=$1
  if [ "$rc" -ge 130 ]; then
    log "[SHUTDOWN] 巡检被中断，终止后续步骤 (exit=$rc)"
    exit "$rc"
  fi
  return 0
}

echo "============================================================"
echo " SWEEP  node=$NODE_ID  data=$DATA_DIR  samples=$SAMPLES"
echo " log=$LOG"
echo "============================================================"
log "SWEEP START node=$NODE_ID data=$DATA_DIR"

step "0/8 隔离验证"
$PY scripts/show_settings.py >> "$LOG" 2>&1; guard $? || exit $?
$PY -c "from app.core.config import settings;import sys;sys.exit(0 if str(settings.data_dir).replace('\\\\','/')=='$DATA_DIR' else 1)" >> "$LOG" 2>&1
if [ $? -ne 0 ]; then log "[FATAL] MS_DATA_DIR 未生效，终止"; exit 1; fi

step "1/8 建表与触发器"
$PY scripts/init_db.py >> "$LOG" 2>&1; guard $? || exit $?

step "2/8 投影对齐"
$PY scripts/resync_projection.py --apply --no-optimize >> "$LOG" 2>&1; guard $? || exit $?

# 在线回收（可选，默认 0=关闭；大批量入库时设 64 压低磁盘峰值）
RECLAIM_ARGS=()
if [ "${MS_RECLAIM_EVERY:-0}" != "0" ]; then
  RECLAIM_ARGS=(--reclaim-every "$MS_RECLAIM_EVERY" --final-reclaim)
fi

step "3/8 补扫入库"
# --no-optimize 会整块跳过 maybe_optimize_tbl，旧的 --optimize-min-interval 1800 在此步无效，已移除
$PY scripts/ingest_all.py "$SAMPLES" --tags "$NODE_ID" --faces --faces-video \
    --batch 16 --no-optimize "${RECLAIM_ARGS[@]}" >> "$LOG" 2>&1; guard $? || exit $?

step "4/8 人脸入库与聚类"
# 此步未给 --no-optimize，--optimize-min-interval 1800 是有效的跨进程 optimize 时间窗，保留
$PY scripts/ingest_faces.py "$SAMPLES" --video --batch 16 --optimize-min-interval 1800 "${RECLAIM_ARGS[@]}" >> "$LOG" 2>&1; guard $? || exit $?
$PY scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500 >> "$LOG" 2>&1; guard $? || exit $?

step "5/8 VLM 标注"
if $PY -c "import httpx;httpx.get('http://127.0.0.1:11434/api/tags',timeout=5)" >/dev/null 2>&1; then
  $PY scripts/annotate_vlm.py --providers ollama --only-missing --concurrency 4 \
      --model ollama=qwen2.5vl:7b --cache "$CACHE" --batch-size 1 >> "$LOG" 2>&1; guard $? || exit $?
  $PY scripts/annotate_vlm.py --apply --cache "$CACHE" >> "$LOG" 2>&1; guard $? || exit $?
else
  log "  [SKIP] Ollama 未就绪，跳过标注"
fi

step "6/8 批准建议"
$PY scripts/approve_all_ai.py --no-optimize >> "$LOG" 2>&1; guard $? || exit $?

step "7/8 投影/索引/对账"
$PY scripts/resync_projection.py --apply --no-optimize >> "$LOG" 2>&1; guard $? || exit $?
$PY scripts/rebuild_indexes.py >> "$LOG" 2>&1; guard $? || exit $?
$PY scripts/reconcile.py >> "$LOG" 2>&1; guard $? || exit $?

step "8/8 全链路体检"
$PY scripts/doctor.py >> "$LOG" 2>&1; guard $? || exit $?
$PY scripts/diagnose_coverage.py >> "$LOG" 2>&1; guard $? || exit $?

log "SWEEP DONE"
echo
echo "完成。日志: $LOG"
echo "关键指标:"
grep -E "assets=|media_vectors 行数|被排除" "$LOG" || true
exit 0
