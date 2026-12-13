#!/bin/sh
set -eu
if [ "$#" != 2 ] || [ "$1" != "--paid" ]; then
    echo 'Usage: ./scripts/rag40.sh --paid OUTPUT_DIRECTORY' >&2
    exit 2
fi
project="rag40-$$"
compose_rag40() {
    docker compose -p "$project" -f docker/compose.t01.yml "$@"
}
trap 'compose_rag40 down -v' EXIT
cache_dir="${HF_HOME:-$HOME/.cache/huggingface}"
mkdir -p "$cache_dir" "$2"
out=$(cd "$2" && pwd)
compose_rag40 run --build --rm -T runner uv run alembic upgrade head
compose_rag40 run --rm -T -e HF_HOME=/hf -e HF_HUB_DISABLE_XET=1 \
    -e HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-0}" -v "$cache_dir:/hf" -v "$out:/output" \
    runner python -m app.rag40 --paid
