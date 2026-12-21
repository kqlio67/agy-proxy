#!/usr/bin/env bash
set -euo pipefail

# Lightweight Electron drop-in wrapper for lite_ls.
# Usage: copy/symlink to /opt/Antigravity/resources/bin/language_server (after backing up original).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PYTHON_BIN="${LITE_LS_PYTHON:-${REPO_ROOT}/.venv/bin/python}"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "lite_ls: python interpreter not found at ${PYTHON_BIN}" >&2
  exit 1
fi

export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
exec "${PYTHON_BIN}" -m lite_ls.server "$@"
