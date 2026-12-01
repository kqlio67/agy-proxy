"""
Diagnostic Doctor for Antigravity Proxy.
Performs comprehensive system, network, account pool, and CLI integration checks.
"""

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any
import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from agy_proxy.auth import (
    AccountPool,
    AccountSession,
    CLOUDCODE_BASE_URL,
    CLOUDCODE_GCP_TOS_BASE_URL,
    GENAI_BASE_URL,
    OAUTH_TOKEN_URL,
    find_existing_token_file,
    quota_percentages,
)

console = Console()


async def validate_account_live(acc: AccountSession) -> dict[str, Any]:
    """
    Performs real authentication validation for a single account:
    refreshes/validates the OAuth token (or API key) against Google and fetches live quotas.
    """
    if hasattr(acc, "validate_live"):
        return await acc.validate_live()

    result: dict[str, Any] = {"token_ok": None, "error": "", "quota_summary": {}}
    try:
        if acc.auth_method == "api_key":
            client = await acc.get_http_client()
            resp = await client.get(
                f"{GENAI_BASE_URL}/models?key={acc.api_key or acc.refresh_token}",
                timeout=10.0,
            )
            result["token_ok"] = resp.status_code == 200
            if not result["token_ok"]:
                result["error"] = f"API key rejected (HTTP {resp.status_code})"
        else:
            await acc.get_valid_token()
            info = await acc.fetch_user_info()
            result["token_ok"] = bool(info)
            if not result["token_ok"]:
                result["error"] = "Token rejected by Google (userinfo check failed)"
            else:
                try:
                    await acc.fetch_cloudcode_user_info()
                except Exception:
                    pass

        try:
            result["quota_summary"] = await acc.fetch_quota() or {}
        except Exception as qe:
            result["error"] = result["error"] or f"Quota fetch failed: {str(qe)[:40]}"
    except Exception as e:
        result["token_ok"] = False
        result["error"] = str(e)[:60]
    return result



async def check_network_endpoints(cloudflare_url: str = None) -> list[dict[str, Any]]:
    """Checks latency and connectivity to Google and Cloudflare endpoints."""
    results = []
    
    endpoints = [
        ("Google OAuth Server", OAUTH_TOKEN_URL, "POST"),
        ("Google CloudCode API", f"{CLOUDCODE_BASE_URL}/v1internal:fetchAvailableModels", "POST"),
        ("Google CloudCode GCP API", f"{CLOUDCODE_GCP_TOS_BASE_URL}/v1internal:fetchAvailableModels", "POST"),
        ("Google AI Studio API", f"{GENAI_BASE_URL}/models", "GET"),
    ]
    if cloudflare_url or os.environ.get("CLOUDFLARE_UPSTREAM_URL"):
        cf = cloudflare_url or os.environ.get("CLOUDFLARE_UPSTREAM_URL")
        endpoints.append(("Cloudflare Edge Proxy", cf.rstrip("/") + "/api/hello", "GET"))

    async with httpx.AsyncClient(timeout=8.0) as client:
        for name, url, method in endpoints:
            start = time.time()
            status_str = "Error"
            latency_ms = 0
            detail = ""
            try:
                if method == "POST":
                    resp = await client.post(url, json={})
                else:
                    resp = await client.get(url)
                latency_ms = int((time.time() - start) * 1000)
                # 200, 400, 401, 403, 404, 405 all mean server is reached and responsive
                if resp.status_code in (200, 400, 401, 403, 404, 405):
                    status_str = "OK"
                    detail = f"{resp.status_code} ({latency_ms}ms)"
                else:
                    status_str = "Degraded"
                    detail = f"HTTP {resp.status_code} ({latency_ms}ms)"
            except httpx.ConnectTimeout:
                status_str = "Timeout"
                detail = "Connection timed out (>8s)"
            except Exception as e:
                status_str = "Failed"
                detail = str(e)[:40]

            results.append({
                "name": name,
                "url": url,
                "status": status_str,
                "latency_ms": latency_ms,
                "detail": detail,
            })

    return results


def check_agy_cli() -> dict[str, Any]:
    """Checks Antigravity CLI (`agy`) binary installation, path, and version."""
    from agy_proxy.web_launcher import find_agy_cli_binary, get_agy_cli_version

    agy_path = find_agy_cli_binary()
    if not agy_path:
        return {
            "installed": False,
            "path": None,
            "version": None,
            "detail": "Antigravity CLI not found in PATH or ~/.local/bin/agy",
        }

    ver = get_agy_cli_version(agy_path) or "Detected"
    return {
        "installed": True,
        "path": str(agy_path),
        "version": ver,
        "detail": f"Installed at {agy_path}",
    }


def check_codex_cli() -> dict[str, Any]:
    """Checks OpenAI Codex CLI installation, binary path, and version."""
    codex_path = shutil.which("codex")
    if not codex_path:
        local_cand = Path.home() / ".local" / "bin" / "codex"
        if local_cand.is_file() and os.access(local_cand, os.X_OK):
            codex_path = str(local_cand)

    if not codex_path:
        return {
            "installed": False,
            "path": None,
            "version": None,
            "detail": "Codex CLI not found in PATH or ~/.local/bin/codex",
        }

    import subprocess
    try:
        ver_output = subprocess.check_output([codex_path, "--version"], stderr=subprocess.STDOUT, text=True, timeout=3).strip()
    except Exception as e:
        ver_output = f"Detected ({e})"

    return {
        "installed": True,
        "path": str(codex_path),
        "version": ver_output,
        "detail": f"Installed at {codex_path}",
    }


def check_claude_cli() -> dict[str, Any]:
    """Checks Claude Code CLI installation, binary path, and version."""
    claude_path = shutil.which("claude")
    if not claude_path:
        return {
            "installed": False,
            "path": None,
            "version": None,
            "detail": "Claude CLI not found in PATH. Install with `npm i -g @anthropic-ai/claude-code`",
        }

    import subprocess
    try:
        ver_output = subprocess.check_output([claude_path, "--version"], stderr=subprocess.STDOUT, text=True, timeout=3).strip()
    except Exception as e:
        ver_output = f"Detected ({e})"

    return {
        "installed": True,
        "path": claude_path,
        "version": ver_output,
        "detail": f"Installed at {claude_path}",
    }


async def run_doctor(host: str = "127.0.0.1", port: int = 8000, cloudflare_url: str = None) -> bool:
    """Executes full diagnostic suite and prints beautiful report."""
    console.print(Panel("[bold cyan]🩺 Antigravity Proxy Diagnostic Doctor[/bold cyan]\n[dim]Checking system health, network endpoints, account tokens, and CLI integrations...[/dim]", border_style="blue"))

    overall_healthy = True

    # 1. Environment & System Table
    env_table = Table(title="1. Environment & System", border_style="blue", show_header=True)
    env_table.add_column("Component", style="cyan")
    env_table.add_column("Status", justify="center")
    env_table.add_column("Details", style="white")

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    env_table.add_row("Python Runtime", "[bold green]✅ OK[/bold green]", f"Python {py_ver} ({sys.executable})")

    existing_token_file = find_existing_token_file()
    token_dir = os.path.expanduser("~/.gemini/antigravity-cli")
    has_token_dir = os.path.isdir(token_dir) or bool(existing_token_file)
    details = str(existing_token_file) if existing_token_file else (token_dir if os.path.isdir(token_dir) else "Not found (Will be created on first login)")
    env_table.add_row(
        "Antigravity Token Storage",
        "[bold green]✅ OK[/bold green]" if has_token_dir else "[bold yellow]⚠️ Missing[/bold yellow]",
        details,
    )

    config_dir = os.path.expanduser("~/.config/agy-proxy")
    has_config = os.path.isdir(config_dir)
    env_table.add_row(
        "Proxy Config Storage",
        "[bold green]✅ OK[/bold green]" if has_config else "[dim]Created on start[/dim]",
        config_dir
    )

    console.print(env_table)
    console.print("")

    # 2. Network Reachability Table
    net_table = Table(title="2. Network Connectivity & Latency", border_style="blue", show_header=True)
    net_table.add_column("Endpoint", style="cyan")
    net_table.add_column("Status", justify="center")
    net_table.add_column("Latency / Detail", style="white")

    net_results = await check_network_endpoints(cloudflare_url=cloudflare_url)
    for res in net_results:
        st = res["status"]
        if st == "OK":
            st_badge = "[bold green]✅ Reachable[/bold green]"
        elif st == "Degraded":
            st_badge = "[bold yellow]⚠️ Degraded[/bold yellow]"
            overall_healthy = False
        else:
            st_badge = "[bold red]❌ Unreachable[/bold red]"
            overall_healthy = False
        net_table.add_row(res["name"], st_badge, res["detail"])

    console.print(net_table)
    console.print("")

    # 3. Account Pool & Quotas Table (with LIVE token validation)
    console.print("[dim]Validating account tokens against Google (live refresh + quota fetch)...[/dim]\n")
    pool_table = Table(title="3. Account Pool & Authentication", border_style="blue", show_header=True)
    pool_table.add_column("Account", style="cyan")
    pool_table.add_column("Type", style="magenta")
    pool_table.add_column("Status", justify="center")
    pool_table.add_column("Region", justify="center", style="blue")
    pool_table.add_column("Token Expiry", style="yellow")
    pool_table.add_column("Gemini Quota", style="green")
    pool_table.add_column("Claude Quota", style="yellow")

    pool = AccountPool()
    pool.load_accounts()

    # Live-validate every account concurrently
    live_results: dict[str, dict[str, Any]] = {}
    if pool.accounts:
        async def _safe_validate(a: AccountSession):
            try:
                return a.account_id, await validate_account_live(a)
            except Exception as e:
                return a.account_id, {"token_ok": False, "error": str(e)[:60], "quota_summary": {}}

        pairs = await asyncio.gather(*[_safe_validate(a) for a in pool.accounts.values()])
        live_results = dict(pairs)

    auth_failures = 0
    if not pool.accounts:
        pool_table.add_row("[bold red]No accounts found[/bold red]", "-", "[bold red]❌ Empty[/bold red]", "-", "-", "-", "-")
        overall_healthy = False
    else:
        for acc in pool.accounts.values():
            live = live_results.get(acc.account_id, {})

            # Status merges enabled/disabled with the live token verdict
            if not acc.enabled:
                status_text = "[yellow]⏸️ Disabled[/yellow]"
            elif live.get("token_ok") is True:
                status_text = "[bold green]✅ Verified[/bold green]"
            elif live.get("token_ok") is False:
                status_text = f"[bold red]❌ Auth Failed[/bold red] [dim]{live.get('error', '')}[/dim]"
                auth_failures += 1
            else:
                status_text = "[dim]? Unknown[/dim]"

            # Check token expiration from cached metadata
            if acc.auth_method == "api_key":
                expiry_text = "[dim]N/A (API Key)[/dim]"
                auth_type_str = "Google AI Studio"
            elif acc.auth_method == "gemini_web":
                expiry_text = "[dim]Web Session (Cookies)[/dim]"
                auth_type_str = "Gemini Web"
            else:
                remaining_sec = int(acc.expiry_timestamp - time.time())
                if remaining_sec > 0:
                    expiry_text = f"Valid ({remaining_sec}s left)"
                else:
                    expiry_text = "[dim]Expired → refreshed just now[/dim]" if live.get("token_ok") else "[dim]Expired[/dim]"
                auth_type_str = "Google OAuth (GCP ToS)" if getattr(acc, "is_gcp_tos", False) else "Google OAuth"
                ai_cred_total = int((getattr(acc, "ai_credits", None) or {}).get("total", 0) or 0)
                if ai_cred_total > 0:
                    auth_type_str += f" [dim]({ai_cred_total} cr)[/dim]"
                elif getattr(acc, "has_g1_credits", False):
                    auth_type_str += " [dim](G1)[/dim]"

            gemini_q, claude_q = quota_percentages(live.get("quota_summary") or {})
            if gemini_q == "?" and claude_q == "?":
                gemini_q = "[dim]n/a[/dim]"
                claude_q = "[dim]n/a[/dim]"

            region_str = f"🌍 {acc.region_code}" if acc.region_code else "[dim]—[/dim]"
            pool_table.add_row(
                f"{acc.name or acc.email} {'⭐' if acc.is_primary else ''}",
                auth_type_str,
                status_text,
                region_str,
                expiry_text,
                gemini_q,
                claude_q,
            )

    if auth_failures:
        overall_healthy = False

    console.print(pool_table)
    console.print("")

    # 4. Coding Agent CLI Integrations (Antigravity agy, Claude Code, Codex)
    agent_table = Table(title="4. Coding Agent CLI Integrations", border_style="blue", show_header=True)
    agent_table.add_column("Integration", style="cyan")
    agent_table.add_column("Status", justify="center")
    agent_table.add_column("Details", style="white")

    # Antigravity CLI (agy v1.5.5+)
    agy_info = check_agy_cli()
    if agy_info["installed"]:
        agent_table.add_row("Antigravity CLI (agy)", "[bold green]✅ Found[/bold green]", f"v{agy_info['version']} ({agy_info['path']})")
        agent_table.add_row("agy Runner (`agy-proxy agy`)", "[bold green]✅ Ready[/bold green]", "Run `agy-proxy agy --mode auto` (routed via proxy)")
        agent_table.add_row("agy ACP Server (`agy-proxy acp`)", "[bold green]✅ Ready[/bold green]", "Agent Client Protocol stdio server for Zed / Neovim / IDEs")
    else:
        agent_table.add_row("Antigravity CLI (agy)", "[dim]Not Found[/dim]", agy_info["detail"])
        agent_table.add_row("agy Runner (`agy-proxy agy`)", "[dim]Unavailable[/dim]", "Install Antigravity CLI into ~/.local/bin/agy or PATH")

    # Claude Code
    cli_info = check_claude_cli()
    if cli_info["installed"]:
        agent_table.add_row("Claude Code CLI Binary", "[bold green]✅ Found[/bold green]", f"{cli_info['version']} ({cli_info['path']})")
    else:
        agent_table.add_row("Claude Code CLI Binary", "[bold yellow]⚠️ Not Found[/bold yellow]", cli_info["detail"])

    has_claude = cli_info["installed"]
    agent_table.add_row(
        "Claude Code (`agy-proxy claude`)",
        "[bold green]✅ Ready[/bold green]" if has_claude else "[dim]Optional (Install via npm)[/dim]",
        "Run `agy-proxy claude` from any directory" if has_claude else "Install: npm install -g @anthropic-ai/claude-code"
    )

    # OpenAI Codex
    codex_info = check_codex_cli()
    if codex_info["installed"]:
        agent_table.add_row("OpenAI Codex CLI Binary", "[bold green]✅ Found[/bold green]", f"{codex_info['version']} ({codex_info['path']})")
        agent_table.add_row("Codex Command (`agy-proxy codex`)", "[bold green]✅ Ready[/bold green]", "Run `agy-proxy codex` with full model catalog")
    else:
        agent_table.add_row("OpenAI Codex CLI Binary", "[dim]Not Found[/dim]", codex_info["detail"])
        agent_table.add_row("Codex Command (`agy-proxy codex`)", "[dim]Optional[/dim]", "Run `agy-proxy setup-codex` or install codex CLI")

    console.print(agent_table)
    console.print("")

    # 5. Antigravity Environments & Web Mode (No-Electron Optimization)
    web_table = Table(title="5. Antigravity Environments & Web Mode", border_style="blue", show_header=True)
    web_table.add_column("Component", style="cyan")
    web_table.add_column("Status", justify="center")
    web_table.add_column("Details", style="white")

    try:
        from agy_proxy.web_launcher import find_agy_cli_binary, find_language_server, get_web_status
        from agy_proxy.patcher import AntigravityIDESettingsConfigurator
        ls_bin = find_language_server()
        if ls_bin:
            is_patched = Path(str(ls_bin) + ".real").is_file()
            patch_info = " [dim](Patched -> Proxy)[/dim]" if is_patched else " [dim](Native/Direct)[/dim]"
            web_table.add_row("Language Server Binary", "[bold green]✅ Found[/bold green]", f"{ls_bin}{patch_info}")

            # Check webm_encoder status
            encoder_cand = ls_bin.parent / "webm_encoder"
            if encoder_cand.is_file():
                try:
                    with open(encoder_cand, "rb") as ef:
                        enc_bytes = ef.read(4096)
                    if b"/usr/grte/v5/lib64" in enc_bytes:
                        web_table.add_row("WebM Encoder Binary", "[bold yellow]⚠️ Unpatched GRTE[/bold yellow]", f"{encoder_cand} (Run web launcher to auto-patch)")
                    else:
                        web_table.add_row("WebM Encoder Binary", "[bold green]✅ Ready[/bold green]", f"{encoder_cand} (Standard glibc)")
                except Exception:
                    web_table.add_row("WebM Encoder Binary", "[dim]Present[/dim]", str(encoder_cand))
        else:
            web_table.add_row("Language Server Binary", "[bold yellow]⚠️ Not Detected[/bold yellow]", "Specify via `agy-proxy config set ls-path <PATH>` or ANTIGRAVITY_LS_PATH")

        web_st = get_web_status()
        if web_st["status"] == "running":
            web_table.add_row("Antigravity Web UI", "[bold green]✅ Active[/bold green]", f"{web_st['url']} (PID: {web_st['pid']})")
        else:
            web_table.add_row("Antigravity Web UI", "[dim]Stopped[/dim]", f"Ready to launch on {web_st['url']} (`agy-proxy web`)")

        if web_st["electron_running"]:
            web_table.add_row("Electron GUI Footprint", "[bold yellow]⚠️ High RAM Overhead[/bold yellow]", "Running Electron window detected. Close it or run `agy-proxy web -k`")
        else:
            web_table.add_row("Electron GUI Footprint", "[bold green]✅ Optimized (0 MB)[/bold green]", "Electron is not running. Memory saved (RAM freed)!")

        agy_bin = find_agy_cli_binary()
        if agy_bin:
            web_table.add_row("agy CLI (v2.6 Hub)", "[bold green]✅ Found[/bold green]", f"{agy_bin} (Supports `agy-proxy web --hub`)")
        else:
            web_table.add_row("agy CLI (v2.6 Hub)", "[dim]Not Found[/dim]", "Optional (`agy --hub` Web Hub fallback active)")

        ide_cfg = AntigravityIDESettingsConfigurator(proxy_url=f"http://{host}:{port}").status()
        if ide_cfg.get("configured"):
            web_table.add_row("IDE Settings (Zero-Patch)", "[bold green]✅ Configured[/bold green]", f"{ide_cfg.get('settings_file')} -> {ide_cfg.get('proxy_url')}")
        else:
            web_table.add_row("IDE Settings (Zero-Patch)", "[dim]Unconfigured[/dim]", f"{ide_cfg.get('settings_file')} (Apply via `agy-proxy patch ide-settings --apply`)")
    except Exception as e:
        web_table.add_row("Web Mode Diagnostics", "[dim]Error[/dim]", str(e))

    console.print(web_table)
    console.print("")

    # Final Verdict Panel
    if overall_healthy and pool.accounts:
        verdict = Panel(
            "[bold green]🎉 ALL SYSTEMS OPERATIONAL AND HEALTHY![/bold green]\n"
            f"[white]• Web Dashboard:[/white] [cyan]http://{host}:{port}[/cyan]\n"
            f"[white]• OpenAI API Base:[/white] [yellow]http://{host}:{port}/v1[/yellow]\n"
            f"[white]• Antigravity CLI:[/white] [magenta]agy-proxy agy[/magenta]\n"
            f"[white]• ACP Stdio Server:[/white] [magenta]agy-proxy acp[/magenta]\n"
            f"[white]• Claude Code CLI:[/white] [magenta]agy-proxy claude[/magenta]\n"
            f"[white]• OpenAI Codex CLI:[/white] [magenta]agy-proxy codex[/magenta]",
            title="[bold green]Doctor Verdict[/bold green]",
            border_style="green",
            padding=(1, 2),
        )
    else:
        verdict = Panel(
            "[bold yellow]⚠️ SOME CHECKS NEED ATTENTION[/bold yellow]\n"
            "[white]Review the warnings above to ensure optimal performance.[/white]",
            title="[bold yellow]Doctor Verdict[/bold yellow]",
            border_style="yellow",
            padding=(1, 2),
        )

    console.print(verdict)
    return overall_healthy
