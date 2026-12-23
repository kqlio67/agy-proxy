# `lite-ls-py` (Archived Python Implementation)

This branch archives the original Python/FastAPI implementation of `lite_ls` — a lightweight, zero-telemetry replacement for Antigravity's `language_server` backed by `agy-proxy`.

> **Status:** Frozen / Archived. Active development continues in the pure Go implementation located in `lite_ls/` on the `main` branch.

## Contents

```text
.
├── README.md
├── .gitignore
└── lite_ls/
    ├── __init__.py
    ├── agy_history.py
    ├── automations.py
    ├── code_index.py
    ├── marketplace.py
    ├── mcp_manager.py
    ├── proxy_client.py
    ├── pty_terminal.py
    ├── search.py
    ├── server.py
    ├── store.py
    ├── test_lite_ls.py
    ├── tools.py
    └── vcs.py
```

## Requirements

- Python 3.10+
- Running `agy-proxy` instance (default: `http://127.0.0.1:8000`)
- Dependencies: `fastapi`, `uvicorn`, `httpx`, `websockets` (and `pytest` / `pytest-asyncio` for tests)

## Usage

Run the server standalone:

```bash
python -m lite_ls.server --port 45901 --proxy-url http://127.0.0.1:8000 --write-discovery
```

Run the test suite:

```bash
pytest lite_ls/test_lite_ls.py -v
```

## Returning to the Active Go Implementation

```bash
git checkout main
```

On `main`, the pure Go `lite_ls` source lives directly under `lite_ls/` (with no `go/` or `py/` subdirectories).
