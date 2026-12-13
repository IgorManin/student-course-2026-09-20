#!/bin/sh
# Run from the repository root. A unique Compose project owns the disposable DB.
set -eu
project="mentor-m567-$$"
compose_m567() {
    docker compose -p "$project" -f docker/compose.t01.yml "$@"
}
trap 'compose_m567 down -v' EXIT
cache_dir="${HF_HOME:-$HOME/.cache/huggingface}"
mkdir -p "$cache_dir"
compose_m567 run --build --rm -T -e API_KEYS=test-key -e RUN_LLM_LIVE=0 \
    -e HF_HOME=/hf -e HF_HUB_DISABLE_XET=1 -e HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-0}" \
    -v "$cache_dir:/hf" runner uv run pytest -s tests/demo_m567.py tests/integration/test_hybrid.py
