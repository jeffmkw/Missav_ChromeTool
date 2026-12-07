#!/bin/bash
# ASR 清扫守护 supervisor：崩溃/被杀 60s 后自动拉起；flock 防重复启动。
# 用法：nohup scripts/asr_sweeper_supervisor.sh >> logs/asr_sweeper_supervisor.log 2>&1 &
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs
exec 9>logs/.asr_sweeper_supervisor.lock
flock -n 9 || { echo "[$(date)] sweeper supervisor 已在运行，退出"; exit 0; }
echo "[$(date)] sweeper supervisor 启动"
VENV_PY=/vol2/1000/Data_project_niu/tool_video_transcript/.venv/bin/python
while true; do
    "$VENV_PY" -u subtitle_pipeline.py sweeper >> logs/asr_sweeper.log 2>&1
    code=$?
    echo "[$(date)] sweeper 退出 code=$code，60s 后重启"
    sleep 60
done
