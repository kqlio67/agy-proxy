#!/usr/bin/env bash
set -euo pipefail

# Smart Electron drop-in wrapper for lite_ls (pure Go binary).
# - If agy-proxy is reachable: runs lite_ls_go routed through agy-proxy.
# - If agy-proxy is offline:
#     * If an original language_server binary is found (and LITE_LS_FORCE_GO!=1),
#       strips local proxy override flags and runs the original language_server directly.
#     * Otherwise runs lite_ls_go directly (using built-in Google Cloud Code OAuth fallback).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GO_BIN="${LITE_LS_GO_BIN:-${SCRIPT_DIR}/lite_ls_go}"
PROXY_URL="${LITE_LS_PROXY_URL:-http://127.0.0.1:8000}"

# Parse proxy URL from passed CLI flags if present.
prev=""
for arg in "$@"; do
  case "${prev}" in
    --api_server_url|--cloud_code_endpoint|--proxy-url)
      if [[ "${arg}" == http://127.0.0.1:* || "${arg}" == http://localhost:* ]]; then
        PROXY_URL="${arg%/}"
      fi
      ;;
  esac
  case "${arg}" in
    --api_server_url=http://127.0.0.1:*|--api_server_url=http://localhost:*)
      PROXY_URL="${arg#--api_server_url=}"
      PROXY_URL="${PROXY_URL%/}"
      ;;
    --cloud_code_endpoint=http://127.0.0.1:*|--cloud_code_endpoint=http://localhost:*)
      PROXY_URL="${arg#--cloud_code_endpoint=}"
      PROXY_URL="${PROXY_URL%/}"
      ;;
    --proxy-url=http://127.0.0.1:*|--proxy-url=http://localhost:*)
      PROXY_URL="${arg#--proxy-url=}"
      PROXY_URL="${PROXY_URL%/}"
      ;;
  esac
  prev="${arg}"
done

proxy_online() {
  if command -v curl >/dev/null 2>&1; then
    curl -sf --max-time 0.4 "${PROXY_URL}/health" >/dev/null 2>&1 && return 0
    curl -sf --max-time 0.4 "${PROXY_URL}/v1/models" >/dev/null 2>&1 && return 0
  fi
  return 1
}

find_orig_ls() {
  local cand
  for cand in \
    "${LITE_LS_ORIG_BIN:-}" \
    "${SCRIPT_DIR}/language_server.real" \
    "${SCRIPT_DIR}/language_server.orig" \
    "/opt/Antigravity/resources/bin/language_server"; do
    if [[ -n "${cand}" && -x "${cand}" && "${cand}" != "${BASH_SOURCE[0]}" ]]; then
      echo "${cand}"
      return 0
    fi
  done
  return 1
}

if proxy_online; then
  if [[ ! -x "${GO_BIN}" ]]; then
    echo "lite_ls: executable not found at ${GO_BIN}. Build with: cd ${SCRIPT_DIR} && go build -ldflags=\"-s -w\" -o lite_ls_go ." >&2
    exit 1
  fi
  exec "${GO_BIN}" "$@"
fi

# Proxy is offline: prefer original language_server if available unless LITE_LS_FORCE_GO=1.
if [[ "${LITE_LS_FORCE_GO:-0}" != "1" ]] && ORIG_BIN="$(find_orig_ls)"; then
  filtered_args=()
  skip_next=0
  for arg in "$@"; do
    if [[ "${skip_next}" -eq 1 ]]; then
      skip_next=0
      continue
    fi
    case "${arg}" in
      --api_server_url|--cloud_code_endpoint|--proxy-url)
        skip_next=1
        continue
        ;;
      --api_server_url=http://127.0.0.1:*|--api_server_url=http://localhost:*|\
      --cloud_code_endpoint=http://127.0.0.1:*|--cloud_code_endpoint=http://localhost:*|\
      --proxy-url=http://127.0.0.1:*|--proxy-url=http://localhost:*)
        continue
        ;;
    esac
    filtered_args+=("${arg}")
  done
  exec "${ORIG_BIN}" "${filtered_args[@]}"
fi

if [[ ! -x "${GO_BIN}" ]]; then
  echo "lite_ls: neither proxy (${PROXY_URL}), original language_server, nor ${GO_BIN} is available." >&2
  exit 1
fi
exec "${GO_BIN}" "$@"
