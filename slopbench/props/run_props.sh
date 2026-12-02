#!/bin/zsh
# usage: run_props.sh <snapshot-dir> <ckpt> <out.json>   (runs the driver in a throwaway container)
export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
ROOT="$HOME/Desktop/CoursesBurdensSimple/course_project_FP/slopbench"
docker run --rm -v "$1":/snap:ro -v "$ROOT/props":/drv:ro -v scb-uv-cache:/cache -e UV_CACHE_DIR=/cache \
  -e HOME=/tmp -w /work slop-code:python3.12 sh -c \
  'cp -r /snap/. /work/ 2>/dev/null; rm -rf .venv; uv venv -q .venv >/dev/null 2>&1; [ -f requirements.txt ] && uv pip install -q --python .venv/bin/python -r requirements.txt >/dev/null 2>&1; .venv/bin/python /drv/prop_driver.py --entry forge.py --ckpt '"$2" > "$3" 2> "$3.err"
