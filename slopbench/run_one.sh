#!/bin/zsh
# usage: run_one.sh <prompt-name> <label> [problem]
set -u
ROOT="$HOME/Desktop/CoursesBurdensSimple/course_project_FP/slopbench"
export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
export SCBENCH_PROBLEMS_PATH="$ROOT/scb-problems"
export TMPDIR="$HOME/.scbtmp"
cd "$ROOT/slop-code-bench"
uv run slop-code -q run --agent codex-0.172.0 --model codex_auth/gpt-6.2-sol \
  --environment docker-python3.12-uv --prompt "$1" --problem "${3:-file_backup}" \
  --no-live-progress thinking=medium save_dir="$ROOT/outputs" save_template="$2" \
  > "$ROOT/logs/$2.log" 2>&1
echo "exit=$? label=$2"
