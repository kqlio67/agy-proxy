"""Local coding agent tools for lite_ls (zero telemetry, pure local execution)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

MAX_OUTPUT_CHARS = 24_000
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "build"}

OPENAI_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file from the local filesystem with optional 1-based line range.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to file (absolute or relative to workspace)."},
                    "start_line": {"type": "integer", "description": "Optional 1-based start line."},
                    "end_line": {"type": "integer", "description": "Optional 1-based inclusive end line."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file (creates parent directories automatically).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to file (absolute or relative to workspace)."},
                    "content": {"type": "string", "description": "Full file content to write."},
                    "append": {"type": "boolean", "description": "Append instead of overwriting."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact target string in an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to file."},
                    "target": {"type": "string", "description": "Exact text to replace."},
                    "replacement": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "List files and subdirectories inside a directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path (defaults to workspace root)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_files",
            "description": "Find files matching a glob pattern inside the workspace (e.g. '**/*.py').",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern."},
                    "path": {"type": "string", "description": "Optional base directory."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_search",
            "description": "Search text/regex across files in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text or regex pattern to search."},
                    "path": {"type": "string", "description": "Optional directory or file path."},
                    "max_results": {"type": "integer", "description": "Maximum matches to return (default 50)."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a shell command in the workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command line to run."},
                    "cwd": {"type": "string", "description": "Optional working directory."},
                    "timeout_sec": {"type": "integer", "description": "Timeout in seconds (default 60)."},
                },
                "required": ["command"],
            },
        },
    },
]


SUBAGENT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "invoke_subagent",
            "description": "Spawn a local child subagent with its own conversation trajectory and tool-calling loop. Returns the subagent's conversationId and final reply.",
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "description": "Short job title for the subagent (e.g. 'Codebase Researcher')."},
                    "prompt": {"type": "string", "description": "Clear task description for the subagent."},
                    "model": {"type": "string", "description": "Optional model ID override."},
                },
                "required": ["role", "prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_message",
            "description": "Send a follow-up message to an existing child subagent by its conversationId.",
            "parameters": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Subagent conversationId."},
                    "message": {"type": "string", "description": "Follow-up prompt for the subagent."},
                },
                "required": ["conversation_id", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_subagents",
            "description": "List or terminate child subagents spawned in the current conversation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "kill", "kill_all"]},
                    "conversation_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Subagent conversationIds to kill (when action='kill').",
                    },
                },
                "required": ["action"],
            },
        },
    },
]

ALL_AGENT_TOOL_SCHEMAS: list[dict[str, Any]] = [*OPENAI_TOOL_SCHEMAS, *SUBAGENT_TOOL_SCHEMAS]


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def _resolve_path(raw: str | None, workspace: Path) -> Path:
    if not raw or not raw.strip():
        return workspace.resolve()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return p.resolve()


def _exec_read_file(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    path = _resolve_path(str(args.get("path") or ""), workspace)
    if not path.is_file():
        err = f"File not found: {path}"
        return err, {
            "type": "CORTEX_STEP_TYPE_VIEW_FILE",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "viewFile": {"absolutePathUri": path.as_uri()},
        }
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(1, int(args.get("start_line") or 1))
    end = min(total, int(args.get("end_line") or total)) if total else 0
    slice_lines = lines[start - 1 : end] if end >= start else []
    body = "\n".join(f"{i}: {line}" for i, line in enumerate(slice_lines, start=start))
    out = _truncate(f"File: {path} (lines {start}-{end} of {total})\n{body}")
    return out, {
        "type": "CORTEX_STEP_TYPE_VIEW_FILE",
        "status": "CORTEX_STEP_STATUS_DONE",
        "viewFile": {
            "absolutePathUri": path.as_uri(),
            "startLine": start,
            "endLine": end,
            "numLines": total,
            "content": _truncate(body, 8000),
        },
    }


def _exec_write_file(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    path = _resolve_path(str(args.get("path") or ""), workspace)
    content = str(args.get("content") or "")
    append = bool(args.get("append", False))
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as fh:
        fh.write(content)
    msg = f"{'Appended to' if append else 'Wrote'} {path} ({len(content)} chars)"
    return msg, {
        "type": "CORTEX_STEP_TYPE_CODE_ACTION",
        "status": "CORTEX_STEP_STATUS_DONE",
        "codeAction": {
            "codeInstruction": msg,
            "actionSpec": {
                "createFile": {
                    "path": {"absoluteUri": path.as_uri()},
                    "overwrite": not append,
                }
            },
        },
    }


def _exec_edit_file(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    path = _resolve_path(str(args.get("path") or ""), workspace)
    target = str(args.get("target") or "")
    replacement = str(args.get("replacement") or "")
    if not path.is_file():
        err = f"File not found: {path}"
        return err, {
            "type": "CORTEX_STEP_TYPE_CODE_ACTION",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "codeAction": {"codeInstruction": err},
        }
    text = path.read_text(encoding="utf-8", errors="replace")
    if not target or target not in text:
        err = f"Target snippet not found in {path}"
        return err, {
            "type": "CORTEX_STEP_TYPE_CODE_ACTION",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "codeAction": {"codeInstruction": err},
        }
    count = text.count(target)
    updated = text.replace(target, replacement)
    path.write_text(updated, encoding="utf-8")
    msg = f"Edited {path} ({count} replacement{'s' if count != 1 else ''})"
    return msg, {
        "type": "CORTEX_STEP_TYPE_CODE_ACTION",
        "status": "CORTEX_STEP_STATUS_DONE",
        "codeAction": {
            "codeInstruction": msg,
            "actionSpec": {
                "createFile": {
                    "path": {"absoluteUri": path.as_uri()},
                    "overwrite": True,
                }
            },
        },
    }


def _exec_list_directory(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    path = _resolve_path(args.get("path"), workspace)
    if not path.is_dir():
        err = f"Directory not found: {path}"
        return err, {
            "type": "CORTEX_STEP_TYPE_LIST_DIRECTORY",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "listDirectory": {"directoryPathUri": path.as_uri(), "results": []},
        }
    entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]
    results = []
    lines = []
    for entry in entries:
        is_dir = entry.is_dir()
        size = 0 if is_dir else entry.stat().st_size
        results.append({"name": entry.name, "isDir": is_dir, "sizeBytes": str(size)})
        lines.append(f"{entry.name}/" if is_dir else f"{entry.name} ({size}B)")
    return _truncate("\n".join(lines) or "(empty directory)"), {
        "type": "CORTEX_STEP_TYPE_LIST_DIRECTORY",
        "status": "CORTEX_STEP_STATUS_DONE",
        "listDirectory": {"directoryPathUri": path.as_uri(), "results": results},
    }


def _exec_find_files(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    pattern = str(args.get("pattern") or "*")
    base = _resolve_path(args.get("path"), workspace)
    matches: list[str] = []
    for p in base.glob(pattern):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        try:
            rel = p.relative_to(workspace)
        except ValueError:
            rel = p
        matches.append(str(rel))
        if len(matches) >= 200:
            break
    out = _truncate("\n".join(matches) or "No matching files.")
    return out, {
        "type": "CORTEX_STEP_TYPE_FIND",
        "status": "CORTEX_STEP_STATUS_DONE",
        "find": {"searchDirectory": str(base), "pattern": pattern, "results": matches},
    }


def _exec_grep_search(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    query = str(args.get("query") or "")
    target = _resolve_path(args.get("path"), workspace)
    max_results = max(1, min(200, int(args.get("max_results") or 50)))
    matches: list[str] = []

    rg = shutil.which("rg")
    if rg:
        try:
            proc = subprocess.run(
                [rg, "--line-number", "--no-heading", "--max-count", "10", query, str(target)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            matches = lines[:max_results]
        except Exception:
            matches = []
    else:
        rx = re.compile(query, re.IGNORECASE)
        files = [target] if target.is_file() else list(target.rglob("*"))
        for fp in files:
            if not fp.is_file() or any(part in SKIP_DIRS for part in fp.parts):
                continue
            try:
                for idx, line in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
                    if rx.search(line):
                        matches.append(f"{fp}:{idx}:{line}")
                        if len(matches) >= max_results:
                            break
            except OSError:
                continue
            if len(matches) >= max_results:
                break

    out = _truncate("\n".join(matches) or "No matches found.")
    return out, {
        "type": "CORTEX_STEP_TYPE_GREP_SEARCH",
        "status": "CORTEX_STEP_STATUS_DONE",
        "grepSearch": {
            "searchPathUri": target.as_uri(),
            "query": query,
            "totalResults": len(matches),
        },
    }


async def _exec_run_command(args: dict[str, Any], workspace: Path) -> tuple[str, dict[str, Any]]:
    command = str(args.get("command") or "")
    cwd = _resolve_path(args.get("cwd"), workspace)
    timeout_sec = max(1, min(300, int(args.get("timeout_sec") or 60)))
    if not command.strip():
        return "Empty command", {
            "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "runCommand": {"commandLine": command, "cwd": str(cwd), "exitCode": 1},
        }
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        output = stdout_bytes.decode("utf-8", errors="replace")
        exit_code = int(proc.returncode or 0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        output = f"Command timed out after {timeout_sec}s"
        exit_code = 124
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise

    out = _truncate(f"Exit code: {exit_code}\n{output}")
    return out, {
        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
        "status": "CORTEX_STEP_STATUS_DONE" if exit_code == 0 else "CORTEX_STEP_STATUS_ERROR",
        "runCommand": {
            "commandLine": command,
            "cwd": str(cwd),
            "exitCode": exit_code,
            "combinedOutput": {"full": _truncate(output, 12_000)},
        },
    }


async def execute_tool(
    name: str,
    arguments: dict[str, Any] | str,
    workspace: Path,
) -> tuple[str, dict[str, Any]]:
    """Execute a local agent tool and return (text_result_for_llm, cortex_step_dict)."""
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            args = {}
    else:
        args = arguments or {}

    try:
        if name == "read_file":
            return _exec_read_file(args, workspace)
        if name == "write_file":
            return _exec_write_file(args, workspace)
        if name == "edit_file":
            return _exec_edit_file(args, workspace)
        if name == "list_directory":
            return _exec_list_directory(args, workspace)
        if name == "find_files":
            return _exec_find_files(args, workspace)
        if name == "grep_search":
            return _exec_grep_search(args, workspace)
        if name == "run_command":
            return await _exec_run_command(args, workspace)
        return f"Unknown tool: {name}", {
            "type": "CORTEX_STEP_TYPE_ERROR_MESSAGE",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "errorMessage": {"error": {"userErrorMessage": f"Unknown tool: {name}"}},
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err = f"Tool {name} failed: {type(exc).__name__}: {exc}"
        return err, {
            "type": "CORTEX_STEP_TYPE_ERROR_MESSAGE",
            "status": "CORTEX_STEP_STATUS_ERROR",
            "errorMessage": {"error": {"userErrorMessage": err}},
        }


def scan_workspace_rules(workspace: Path) -> list[dict[str, Any]]:
    """Discover local AGENTS.md / GEMINI.md / .agents/rules/*.md without telemetry."""
    found: list[dict[str, Any]] = []
    candidates = [workspace / "AGENTS.md", workspace / "GEMINI.md"]
    rules_dir = workspace / ".agents" / "rules"
    if rules_dir.is_dir():
        candidates.extend(sorted(rules_dir.glob("*.md")))
    for p in candidates:
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            found.append({
                "name": p.name,
                "path": str(p),
                "uri": p.as_uri(),
                "content": content[:8000],
            })
    return found


def scan_workspace_workflows(workspace: Path) -> list[dict[str, Any]]:
    """Discover .agents/workflows/*.md files."""
    wf_dir = workspace / ".agents" / "workflows"
    if not wf_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(wf_dir.glob("*.md")):
        if p.is_file():
            out.append({"name": p.stem, "path": str(p), "uri": p.as_uri()})
    return out


def scan_local_skills(workspace: Path) -> list[dict[str, Any]]:
    """Discover local SKILL.md files from workspace, builtin skills, and installed plugins."""
    roots = [
        workspace / ".agents" / "skills",
        Path.home() / ".gemini" / "antigravity" / "builtin" / "skills",
    ]
    plugins_dir = Path.home() / ".config" / "agy-proxy" / "plugins"
    if plugins_dir.is_dir():
        for plugin_entry in sorted(plugins_dir.iterdir()):
            sk_dir = plugin_entry / "skills"
            if sk_dir.is_dir():
                roots.append(sk_dir)
    seen: set[str] = set()
    skills: list[dict[str, Any]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            name = skill_md.parent.name
            if name in seen:
                continue
            seen.add(name)
            description = ""
            try:
                head = skill_md.read_text(encoding="utf-8", errors="replace")[:600]
                m = re.search(r"^description:\s*(.+)$", head, re.MULTILINE)
                if m:
                    description = m.group(1).strip()
            except OSError:
                pass
            skills.append({
                "name": name,
                "description": description,
                "path": str(skill_md),
                "uri": skill_md.as_uri(),
            })
    return skills


def build_agent_system_prompt(
    workspace: Path,
    *,
    allow_subagents: bool = True,
    mode: str = "default",
    custom_prompt: str = "",
    include_workspace_rules: bool = True,
) -> str:
    """Build a compact local-only system prompt with workspace context, rules, and override modes."""
    norm_mode = (mode or "default").strip().lower()
    custom = (custom_prompt or "").strip()
    rules_parts: list[str] = []
    if include_workspace_rules:
        for rule in scan_workspace_rules(workspace)[:3]:
            rules_parts.append(f"\n--- Project rule: {rule['name']} ---\n{rule['content'][:3000]}")

    if norm_mode == "empty":
        return "\n".join(rules_parts).lstrip("\n") if rules_parts else ""

    if norm_mode == "replace":
        parts = [custom] if custom else []
        parts.extend(rules_parts)
        return "\n".join(parts).strip()

    tools_desc = "read_file, write_file, edit_file, list_directory, find_files, grep_search, run_command"
    if allow_subagents:
        tools_desc += ", invoke_subagent, send_message, manage_subagents"
    import platform

    os_name = platform.system().lower() or "unknown"
    shell_raw = os.environ.get("SHELL") or os.environ.get("COMSPEC") or ""
    shell_name = Path(shell_raw).name if shell_raw else ("cmd" if os_name == "windows" else "sh")
    parts = [
        "You are a coding assistant working in a local workspace.",
        f"Workspace: {workspace}",
        f"Environment: {os_name} ({shell_name})",
        f"Tools: {tools_desc}.",
        "- Read files before editing; make minimal, focused changes.",
        "- Run relevant tests or commands to verify edits. Never fabricate outputs.",
        "- Be concise and reply in the user's language.",
    ]
    parts.extend(rules_parts)
    if norm_mode == "append" and custom:
        parts.append(f"\n{custom}")
    return "\n".join(parts)
