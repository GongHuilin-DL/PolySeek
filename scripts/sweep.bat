@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
REM === 关键：让 Python 全链路强制 UTF-8 ===
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

REM ============================================================
REM  PolySeek 增量闭环巡检
REM  用法: scripts\sweep.bat [DATA_DIR] [NODE_ID] [SAMPLES_SUBDIR]
REM  例:   scripts\sweep.bat data-a node-A
REM        scripts\sweep.bat data-b node-B
REM  建议: 每 10 分钟由任务计划调用；watcher 可同时运行（WAL 并发安全）
REM ============================================================

set "DATA_DIR=%~1"
if "%DATA_DIR%"=="" set "DATA_DIR=data-a"
set "NODE_ID=%~2"
if "%NODE_ID%"=="" set "NODE_ID=node-A"
set "SUBDIR=%~3"
if "%SUBDIR%"=="" set "SUBDIR=samples"

set "ROOT=%~dp0.."
pushd "%ROOT%" || (echo [FATAL] 无法进入项目根目录 & exit /b 1)

call conda activate animatediff
if errorlevel 1 (echo [FATAL] conda activate 失败 & popd & exit /b 1)

set "MS_NODE_ID=%NODE_ID%"
set "MS_DATA_DIR=%DATA_DIR%"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"
set "NO_ALBUMENTATIONS_UPDATE=1"

set "SAMPLES=%DATA_DIR%\%SUBDIR%"
set "ANNOT=%DATA_DIR%\annot"
set "CACHE=%ANNOT%\vlm_cache.jsonl"
set "LOGDIR=%DATA_DIR%\logs"

if not exist "%SAMPLES%" mkdir "%SAMPLES%"
if not exist "%ANNOT%"   mkdir "%ANNOT%"
if not exist "%LOGDIR%"  mkdir "%LOGDIR%"

for /f "tokens=1-3 delims=/:. " %%a in ("%TIME%") do set "STAMP=%%a%%b%%c"
set "LOG=%LOGDIR%\sweep_%DATE:~0,4%%DATE:~5,2%%DATE:~8,2%_%STAMP%.log"

echo ============================================================
echo  SWEEP  node=%NODE_ID%  data=%DATA_DIR%  samples=%SAMPLES%
echo  log=%LOG%
echo ============================================================
call :log "SWEEP START node=%NODE_ID% data=%DATA_DIR%"

REM ---- 0. 隔离验证 ----
call :step "0/8 隔离验证"
python scripts\show_settings.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
python -c "from app.core.config import settings;import sys;sys.exit(0 if str(settings.data_dir).replace('\\','/')=='%DATA_DIR:/=%' else 1)"
if errorlevel 1 (
  call :log "[FATAL] MS_DATA_DIR 未生效，终止"
  popd & exit /b 1
)

REM ---- 1. 建表/触发器（幂等） ----
call :step "1/8 建表与触发器"
python scripts\init_db.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 2. 投影对齐（修 watcher/历史漂移） ----
call :step "2/8 投影对齐"
python scripts\resync_projection.py --apply --no-optimize >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 在线回收（可选，默认 0=关闭；大批量入库时设 64 压低磁盘峰值） ----
if not defined MS_RECLAIM_EVERY set "MS_RECLAIM_EVERY=0"
set "RECLAIM_ARGS="
if not "%MS_RECLAIM_EVERY%"=="0" set "RECLAIM_ARGS=--reclaim-every %MS_RECLAIM_EVERY% --final-reclaim"

REM ---- 3. 补扫入库（含目录符号链接；兜住丢事件） ----
call :step "3/8 补扫入库"
REM --no-optimize 会整块跳过 maybe_optimize_tbl，旧的 --optimize-min-interval 1800 在此步无效，已移除
python scripts\ingest_all.py "%SAMPLES%" --tags %NODE_ID% --faces --faces-video --batch 16 --no-optimize %RECLAIM_ARGS% >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 4. 人脸增量 + 聚类 ----
call :step "4/8 人脸入库与聚类"
REM 此步未给 --no-optimize，--optimize-min-interval 1800 是有效的跨进程 optimize 时间窗，保留
python scripts\ingest_faces.py "%SAMPLES%" --video --batch 16 --optimize-min-interval 1800 %RECLAIM_ARGS% >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
python scripts\cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500 >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 5. VLM 标注（仅缺失；Ollama 不在线则跳过） ----
call :step "5/8 VLM 标注"
python -c "import httpx;httpx.get('http://127.0.0.1:11434/api/tags',timeout=5)" >nul 2>&1
if errorlevel 1 (
  call :log "  [SKIP] Ollama 未就绪，跳过标注"
) else (
  python scripts\annotate_vlm.py --providers ollama --only-missing ^
      --concurrency 4 --model ollama=qwen2.5vl:7b --cache "%CACHE%" --batch-size 1 >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
  python scripts\annotate_vlm.py --apply --cache "%CACHE%" >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
)

REM ---- 6. 批准 AI 建议（触发 is_searchable 置位） ----
call :step "6/8 批准建议"
python scripts\approve_all_ai.py --no-optimize >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 7. 投影再对齐 + 索引/碎片 + 对账 ----
call :step "7/8 投影/索引/对账"
python scripts\resync_projection.py --apply --no-optimize >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
python scripts\rebuild_indexes.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
python scripts\reconcile.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

REM ---- 8. 体检 ----
call :step "8/8 全链路体检"
python scripts\doctor.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt
python scripts\diagnose_coverage.py >> "%LOG%" 2>&1
if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt

call :log "SWEEP DONE"
echo.
echo 完成。日志: %LOG%
echo 关键指标:
findstr /C:"assets=" /C:"media_vectors 行数" /C:"被排除" "%LOG%"
popd
endlocal
exit /b 0

:interrupt
if "%STOPCODE%"=="" set "STOPCODE=130"
call :log "[SHUTDOWN] 巡检被中断，终止后续步骤 (exit=%STOPCODE%)"
popd
endlocal & exit /b %STOPCODE%

:step
echo [%TIME:~0,8%] %~1
>> "%LOG%" echo.
>> "%LOG%" echo ===== %~1 =====
exit /b 0

:log
echo [%TIME:~0,8%] %~1
>> "%LOG%" echo [%DATE% %TIME%] %~1
exit /b 0