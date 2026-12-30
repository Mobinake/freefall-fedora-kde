#!/usr/bin/env bash
# Launch llama-server for local Holo2-4B visual grounding on loopback only.
# This script never installs packages or downloads model files.

set -euo pipefail

LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-llama-server}"
HOLO2_MODEL_DIR="${HOLO2_MODEL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/freefall/models/holo2}"
HOLO2_MODEL_FILE="${HOLO2_MODEL_FILE:-Holo2-4B-Q6_K.gguf}"
HOLO2_MMPROJ_FILE="${HOLO2_MMPROJ_FILE:-mmproj-Holo2-4B-f16.gguf}"
HOLO2_HOST="${HOLO2_HOST:-127.0.0.1}"
HOLO2_PORT="${HOLO2_PORT:-8089}"
HOLO2_CTX_SIZE="${HOLO2_CTX_SIZE:-3072}"
HOLO2_GPU_LAYERS="${HOLO2_GPU_LAYERS:-99}"
HOLO2_PARALLEL="${HOLO2_PARALLEL:-1}"
HOLO2_ALIAS="${HOLO2_ALIAS:-holo2-4b}"
HOLO2_EXTRA_ARGS="${HOLO2_EXTRA_ARGS:-}"

mode="run"

usage() {
  cat <<'EOF'
Usage: start_holo2.sh [--dry-run | --check | --help]

Start llama-server with Holo2-4B for Freefall local pointer grounding.
Never installs packages or downloads GGUF files.

Options:
  --dry-run   Validate arguments and print the llama-server command without
              requiring the binary or model files to exist.
  --check     Verify that llama-server, the GGUF model, and mmproj exist.
  --help, -h  Show this help message.

Environment variables:
  LLAMA_SERVER_BIN   Path or command name for llama-server (default: llama-server)
  HOLO2_MODEL_DIR    Model directory (default: ${XDG_DATA_HOME:-$HOME/.local/share}/freefall/models/holo2)
  HOLO2_MODEL_FILE   GGUF filename or absolute path (default: Holo2-4B-Q6_K.gguf)
  HOLO2_MMPROJ_FILE  mmproj filename or absolute path (default: mmproj-Holo2-4B-f16.gguf)
  HOLO2_HOST         Bind address (default: 127.0.0.1)
  HOLO2_PORT         Bind port (default: 8089)
  HOLO2_CTX_SIZE     Context size (default: 3072)
  HOLO2_GPU_LAYERS   GPU offload layers (default: 99)
  HOLO2_PARALLEL     Parallel decode slots (default: 1)
  HOLO2_ALIAS        Model alias exposed by /v1/chat/completions (default: holo2-4b)
  HOLO2_EXTRA_ARGS   Optional whitespace-separated extra llama-server flags
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      mode="dry-run"
      shift
      ;;
    --check)
      mode="check"
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      printf 'error: unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

require_uint() {
  local name="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]]; then
    printf 'error: %s must be a non-negative integer, got: %s\n' "$name" "$value" >&2
    exit 2
  fi
}

require_pos_int() {
  local name="$1"
  local value="$2"
  require_uint "$name" "$value"
  if [[ "$value" -eq 0 ]]; then
    printf 'error: %s must be greater than 0\n' "$name" >&2
    exit 2
  fi
}

resolve_model_path() {
  local candidate="$1"
  if [[ "$candidate" = /* ]]; then
    printf '%s' "$candidate"
  else
    printf '%s/%s' "${HOLO2_MODEL_DIR%/}" "$candidate"
  fi
}

require_pos_int "HOLO2_PORT" "$HOLO2_PORT"
if [[ "$HOLO2_PORT" -gt 65535 ]]; then
  printf 'error: HOLO2_PORT must be between 1 and 65535, got: %s\n' "$HOLO2_PORT" >&2
  exit 2
fi
require_pos_int "HOLO2_CTX_SIZE" "$HOLO2_CTX_SIZE"
require_uint "HOLO2_GPU_LAYERS" "$HOLO2_GPU_LAYERS"
require_pos_int "HOLO2_PARALLEL" "$HOLO2_PARALLEL"

model_path="$(resolve_model_path "$HOLO2_MODEL_FILE")"
mmproj_path="$(resolve_model_path "$HOLO2_MMPROJ_FILE")"

# why: 1920x1080 Qwen3-VL prompts use ~2093 tokens (exceeding 2048); --ctx-size 3072 and
# --parallel 1 fit both 1280x720 and native 1080p comfortably inside 8 GB VRAM.
cmd=(
  "$LLAMA_SERVER_BIN"
  --model "$model_path"
  --mmproj "$mmproj_path"
  --host "$HOLO2_HOST"
  --port "$HOLO2_PORT"
  --ctx-size "$HOLO2_CTX_SIZE"
  --n-gpu-layers "$HOLO2_GPU_LAYERS"
  --parallel "$HOLO2_PARALLEL"
  --alias "$HOLO2_ALIAS"
)

if [[ -n "$HOLO2_EXTRA_ARGS" ]]; then
  read -r -a extra_args <<< "$HOLO2_EXTRA_ARGS"
  cmd+=("${extra_args[@]}")
fi

print_command() {
  local first=1
  local arg
  for arg in "${cmd[@]}"; do
    if [[ "$first" -eq 1 ]]; then
      printf '%q' "$arg"
      first=0
    else
      printf ' %q' "$arg"
    fi
  done
  printf '\n'
}

check_prereqs() {
  local missing=0
  local resolved_bin=""

  if [[ "$LLAMA_SERVER_BIN" = */* ]]; then
    if [[ -x "$LLAMA_SERVER_BIN" ]]; then
      resolved_bin="$LLAMA_SERVER_BIN"
    fi
  else
    resolved_bin="$(command -v "$LLAMA_SERVER_BIN" 2>/dev/null || true)"
  fi

  if [[ -z "$resolved_bin" ]]; then
    printf 'error: llama-server binary not found (%s). Build or install llama.cpp with Vulkan (recommended for AMD RX 6600) or set LLAMA_SERVER_BIN.\n' "$LLAMA_SERVER_BIN" >&2
    missing=1
  fi

  if [[ ! -f "$model_path" ]]; then
    printf 'error: model file not found: %s\n' "$model_path" >&2
    printf '       Place Holo2-4B Q6_K GGUF in HOLO2_MODEL_DIR or set HOLO2_MODEL_FILE. See docs/LOCAL_GROUNDER_SETUP.md.\n' >&2
    missing=1
  fi

  if [[ ! -f "$mmproj_path" ]]; then
    printf 'error: mmproj file not found: %s\n' "$mmproj_path" >&2
    printf '       Place the matching Holo2-4B mmproj GGUF in HOLO2_MODEL_DIR or set HOLO2_MMPROJ_FILE. See docs/LOCAL_GROUNDER_SETUP.md.\n' >&2
    missing=1
  fi

  if [[ "$missing" -ne 0 ]]; then
    exit 1
  fi
}

case "$mode" in
  dry-run)
    print_command
    exit 0
    ;;
  check)
    check_prereqs
    printf 'ok: binary=%s model=%s mmproj=%s endpoint=http://%s:%s/v1/chat/completions alias=%s\n' \
      "$LLAMA_SERVER_BIN" "$model_path" "$mmproj_path" "$HOLO2_HOST" "$HOLO2_PORT" "$HOLO2_ALIAS"
    exit 0
    ;;
  run)
    check_prereqs
    exec "${cmd[@]}"
    ;;
esac
