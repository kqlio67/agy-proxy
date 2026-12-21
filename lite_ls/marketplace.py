"""Lightweight client for Antigravity remote plugin catalog (aicode.googleapis.com).

Reuses the existing local OAuth account from ~/.config/agy-proxy/accounts.json
(zero language_server binary, zero telemetry, zero secret logging).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

DEFAULT_PLUGINS_DIR = Path.home() / ".config" / "agy-proxy" / "plugins"

AICODE_BASE_URL = "https://aicode.googleapis.com"
LIST_PLUGINS_URL = f"{AICODE_BASE_URL}/v1alpha/remote:listPlugins?returnToApp=antigravity"
SEARCH_EXTENSIONS_URL = (
    f"{AICODE_BASE_URL}/v1alpha/remote:searchExtensions"
    "?catalogs=antigravity-plugins-official"
    "&catalogs=antigravity-plugins-partners"
    "&order=ENABLED_USERS&pageSize=100"
)


def _get_auth_constants() -> dict[str, Any]:
    try:
        from agy_proxy.auth.constants import (
            DEFAULT_ACCOUNTS_FILE,
            DEFAULT_CLIENT_ID,
            DEFAULT_CLIENT_SECRET,
            OAUTH_TOKEN_URL,
            USER_AGENT,
        )

        return {
            "accounts_file": DEFAULT_ACCOUNTS_FILE,
            "client_id": DEFAULT_CLIENT_ID,
            "client_secret": DEFAULT_CLIENT_SECRET,
            "token_url": OAUTH_TOKEN_URL,
            "user_agent": USER_AGENT,
        }
    except Exception:
        return {
            "accounts_file": Path.home() / ".config" / "agy-proxy" / "accounts.json",
            "client_id": "",
            "client_secret": "",
            "token_url": "https://oauth2.googleapis.com/token",
            "user_agent": "antigravity/hub/2.42.0 (aidev_client; os_type=linux; arch=amd64; cl=1047352452)",
        }


class MarketplaceClient:
    """Fetches and caches the plugin catalog from aicode.googleapis.com."""

    def __init__(self, cache_ttl: float = 300.0, plugins_dir: Path | None = None) -> None:
        self.cache_ttl = cache_ttl
        self.plugins_dir = Path(plugins_dir) if plugins_dir is not None else DEFAULT_PLUGINS_DIR
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._plugins_cache: list[dict[str, Any]] | None = None
        self._plugins_cache_ts: float = 0.0
        self._extensions_cache: list[dict[str, Any]] | None = None
        self._extensions_cache_ts: float = 0.0

    def _load_account(self) -> dict[str, Any] | None:
        cfg = _get_auth_constants()
        accounts_file: Path = cfg["accounts_file"]
        if not accounts_file.is_file():
            return None
        try:
            data = json.loads(accounts_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        items = data if isinstance(data, list) else (data.get("accounts") if isinstance(data, dict) else [])
        if not isinstance(items, list):
            return None
        # Prefer primary consumer account with a refresh_token or access_token.
        consumer = [
            it for it in items
            if isinstance(it, dict)
            and it.get("auth_method", "consumer") == "consumer"
            and (it.get("refresh_token") or it.get("access_token"))
        ]
        if not consumer:
            return None
        primary = [it for it in consumer if it.get("is_primary")]
        return primary[0] if primary else consumer[0]

    async def _get_access_token(self) -> str:
        env_tok = os.environ.get("LITE_LS_ACCESS_TOKEN", "").strip()
        if env_tok:
            return env_tok

        now = time.time()
        if self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        acc = self._load_account()
        if not acc:
            return ""

        cached_tok = str(acc.get("access_token") or "").strip()
        expires_at = float(acc.get("expires_at") or 0.0)
        if cached_tok and expires_at > now + 60:
            self._access_token = cached_tok
            self._token_expires_at = expires_at
            return cached_tok

        refresh_tok = str(acc.get("refresh_token") or "").strip()
        cfg = _get_auth_constants()
        if not refresh_tok or not cfg["client_id"] or not cfg["client_secret"]:
            return cached_tok

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    cfg["token_url"],
                    data={
                        "client_id": cfg["client_id"],
                        "client_secret": cfg["client_secret"],
                        "refresh_token": refresh_tok,
                        "grant_type": "refresh_token",
                    },
                )
                resp.raise_for_status()
                tok_data = resp.json()
            new_tok = str(tok_data.get("access_token") or "").strip()
            expires_in = float(tok_data.get("expires_in") or 3600.0)
            if new_tok:
                self._access_token = new_tok
                self._token_expires_at = now + expires_in
                return new_tok
        except Exception:
            return cached_tok
        return ""

    async def list_plugins(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._plugins_cache is not None
            and (now - self._plugins_cache_ts) < self.cache_ttl
        ):
            return list(self._plugins_cache)

        token = await self._get_access_token()
        if not token:
            return list(self._plugins_cache or [])

        cfg = _get_auth_constants()
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": cfg["user_agent"],
            "X-Aicode-Account-Track": "consumer",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(LIST_PLUGINS_URL, headers=headers)
                if resp.status_code == 401:
                    # Force token refresh once on 401.
                    self._access_token = ""
                    self._token_expires_at = 0.0
                    token = await self._get_access_token()
                    if not token:
                        return list(self._plugins_cache or [])
                    headers["Authorization"] = f"Bearer {token}"
                    resp = await client.get(LIST_PLUGINS_URL, headers=headers)
                resp.raise_for_status()
                payload = resp.json()
            plugins = payload.get("plugins") if isinstance(payload, dict) else []
            if isinstance(plugins, list):
                self._plugins_cache = plugins
                self._plugins_cache_ts = now
                return list(plugins)
        except Exception:
            return list(self._plugins_cache or [])
        return []

    async def search_extensions(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._extensions_cache is not None
            and (now - self._extensions_cache_ts) < self.cache_ttl
        ):
            return list(self._extensions_cache)

        token = await self._get_access_token()
        if not token:
            return list(self._extensions_cache or [])

        cfg = _get_auth_constants()
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": cfg["user_agent"],
            "X-Aicode-Account-Track": "consumer",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(SEARCH_EXTENSIONS_URL, headers=headers)
                if resp.status_code == 401:
                    self._access_token = ""
                    self._token_expires_at = 0.0
                    token = await self._get_access_token()
                    if not token:
                        return list(self._extensions_cache or [])
                    headers["Authorization"] = f"Bearer {token}"
                    resp = await client.get(SEARCH_EXTENSIONS_URL, headers=headers)
                resp.raise_for_status()
                payload = resp.json()
            exts = payload.get("extensions") if isinstance(payload, dict) else []
            if isinstance(exts, list):
                self._extensions_cache = exts
                self._extensions_cache_ts = now
                return list(exts)
        except Exception:
            return list(self._extensions_cache or [])
        return []

    @staticmethod
    def _extension_to_marketplace_item(ext: dict[str, Any]) -> dict[str, Any]:
        details = ext.get("details") if isinstance(ext.get("details"), dict) else {}
        metrics = ext.get("metrics") if isinstance(ext.get("metrics"), dict) else {}
        plugin_id = str(ext.get("name") or "")
        catalog = str(ext.get("catalog") or "")
        author_name = str(details.get("authorName") or "").strip()
        author_url = str(details.get("authorUrl") or "").strip()
        item: dict[str, Any] = {
            "id": str(ext.get("id") or ""),
            "displayName": str(details.get("displayName") or plugin_id),
            "description": str(details.get("description") or ""),
            "version": str(details.get("version") or ""),
            "logo": str(details.get("logoUrl") or ""),
            "homepageUrl": str(details.get("homepageUrl") or ""),
            "repositoryUrl": str(details.get("repositoryUrl") or ""),
            "marketplace": catalog,
            "plugin": {
                "pluginId": plugin_id,
                "archiveUrl": str(details.get("archiveUrl") or ""),
                "archiveSha256": str(details.get("archiveSha256") or ""),
            },
            "enabledUserCount": str(metrics.get("enabledUserCount") or "0"),
            "installCount": str(metrics.get("installCount") or "0"),
            "installed": False,
        }
        if author_name or author_url:
            item["author"] = {
                "name": author_name,
                **({"url": author_url} if author_url else {}),
            }
        return item

    @staticmethod
    def _plugin_to_marketplace_item(plugin: dict[str, Any]) -> dict[str, Any]:
        plugin_id = str(plugin.get("pluginId") or "")
        catalog_id = str(plugin.get("catalogId") or plugin_id)
        catalog = catalog_id.split("/", 1)[0] if "/" in catalog_id else "antigravity-plugins-official"
        return {
            "id": catalog_id,
            "displayName": str(plugin.get("displayName") or plugin_id),
            "description": str(plugin.get("description") or ""),
            "version": str(plugin.get("version") or ""),
            "logo": str(plugin.get("logoUri") or ""),
            "marketplace": catalog,
            "plugin": {
                "pluginId": plugin_id,
                "bundleUri": str(plugin.get("bundleUri") or ""),
            },
            "installed": bool(plugin.get("remoteInstalled", False)),
            "authRequired": bool(plugin.get("authRequired", False)),
        }

    @staticmethod
    def _build_groups(customizations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        official_ids = [
            c["id"] for c in customizations
            if c.get("marketplace") == "antigravity-plugins-official"
        ]
        partner_ids = [
            c["id"] for c in customizations
            if c.get("marketplace") == "antigravity-plugins-partners"
        ]
        other_ids = [
            c["id"] for c in customizations
            if c.get("marketplace") not in ("antigravity-plugins-official", "antigravity-plugins-partners")
        ]
        groups: list[dict[str, Any]] = []
        if official_ids:
            groups.append({
                "id": "official",
                "displayName": "Official",
                "description": "Official Antigravity plugins",
                "memberIds": official_ids,
                "nextPageToken": "",
            })
        if partner_ids:
            groups.append({
                "id": "partners",
                "displayName": "Partners",
                "description": "Partner plugins and integrations",
                "memberIds": partner_ids,
                "nextPageToken": "",
            })
        if other_ids:
            groups.append({
                "id": "community",
                "displayName": "More Plugins",
                "description": "Additional plugins",
                "memberIds": other_ids,
                "nextPageToken": "",
            })
        return groups

    async def get_featured(self) -> dict[str, Any]:
        exts = await self.search_extensions()
        if exts:
            items = [self._extension_to_marketplace_item(e) for e in exts[:12]]
        else:
            plugins = await self.list_plugins()
            items = [self._plugin_to_marketplace_item(p) for p in plugins[:12]]
        featured = (
            [{"id": "popular", "eyebrow": "Popular", "memberIds": [it["id"] for it in items]}]
            if items
            else []
        )
        return {"customizations": items, "featured": featured}

    async def search(self, query: str = "", group_id: str = "") -> dict[str, Any]:
        q = query.strip().lower()
        gid = group_id.strip().lower()
        exts = await self.search_extensions()
        if exts:
            if q:
                exts = [
                    e for e in exts
                    if q in str(e.get("name") or "").lower()
                    or q in str(e.get("id") or "").lower()
                    or q in str((e.get("details") or {}).get("displayName") or "").lower()
                    or q in str((e.get("details") or {}).get("description") or "").lower()
                    or any(
                        q in str(kw).lower()
                        for kw in ((e.get("details") or {}).get("keywords") or [])
                    )
                ]
            items = [self._extension_to_marketplace_item(e) for e in exts]
        else:
            plugins = await self.list_plugins()
            if q:
                plugins = [
                    p for p in plugins
                    if q in str(p.get("pluginId") or "").lower()
                    or q in str(p.get("displayName") or "").lower()
                    or q in str(p.get("description") or "").lower()
                    or any(
                        q in str(sk.get("name") or "").lower()
                        or q in str(sk.get("description") or "").lower()
                        for sk in (p.get("skills") or [])
                        if isinstance(sk, dict)
                    )
                ]
            items = [self._plugin_to_marketplace_item(p) for p in plugins]

        groups = self._build_groups(items)
        if gid:
            matched_group = next((g for g in groups if g["id"] == gid), None)
            if matched_group is not None:
                allowed = set(matched_group["memberIds"])
                items = [it for it in items if it["id"] in allowed]
                groups = [matched_group]
            else:
                items = []
                groups = []
        return {
            "customizations": items,
            "groups": groups,
            "bundles": [],
            "nextPageToken": "",
        }

    async def get_customization(self, customization_id: str) -> dict[str, Any]:
        cid = customization_id.strip()
        exts = await self.search_extensions()
        for ext in exts:
            if str(ext.get("id") or "") == cid or str(ext.get("name") or "") == cid:
                return self._extension_to_marketplace_item(ext)
        plugins = await self.list_plugins()
        for p in plugins:
            if str(p.get("catalogId") or "") == cid or str(p.get("pluginId") or "") == cid:
                return self._plugin_to_marketplace_item(p)
        return {}

    async def install_customization(self, customization_id: str) -> dict[str, Any]:
        cid = customization_id.strip()
        if not cid:
            return {"success": False, "message": "Missing plugin id", "installDir": ""}

        exts = await self.search_extensions()
        ext = next(
            (e for e in exts if str(e.get("id") or "") == cid or str(e.get("name") or "") == cid),
            None,
        )
        if ext is None:
            return {"success": False, "message": f"Plugin not found in marketplace: {cid}", "installDir": ""}

        details = ext.get("details") if isinstance(ext.get("details"), dict) else {}
        archive_url = str(details.get("archiveUrl") or "").strip()
        expected_sha = str(details.get("archiveSha256") or "").strip().lower()
        plugin_name = str(ext.get("name") or cid.split("/")[-1]).strip()
        safe_name = "".join(ch for ch in plugin_name if ch.isalnum() or ch in ("-", "_")) or "plugin"
        if not archive_url:
            return {"success": False, "message": f"No download archiveUrl for {cid}", "installDir": ""}

        try:
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                resp = await client.get(archive_url)
                resp.raise_for_status()
                raw_zip = resp.content
        except Exception as exc:
            return {"success": False, "message": f"Download failed: {exc}", "installDir": ""}

        if expected_sha:
            actual_sha = hashlib.sha256(raw_zip).hexdigest().lower()
            if actual_sha != expected_sha:
                return {
                    "success": False,
                    "message": f"SHA-256 mismatch for {safe_name}",
                    "installDir": "",
                }

        target_dir = (self.plugins_dir / safe_name).resolve()
        root_dir = self.plugins_dir.resolve()
        if not str(target_dir).startswith(str(root_dir) + os.sep):
            return {"success": False, "message": "Invalid plugin target directory", "installDir": ""}

        try:
            self.plugins_dir.mkdir(parents=True, exist_ok=True)
            if target_dir.exists():
                shutil.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                for member in zf.infolist():
                    dest = (target_dir / member.filename).resolve()
                    if not str(dest).startswith(str(target_dir) + os.sep) and dest != target_dir:
                        continue
                    zf.extract(member, target_dir)
            meta = {
                "id": str(ext.get("id") or cid),
                "name": safe_name,
                "displayName": str(details.get("displayName") or safe_name),
                "description": str(details.get("description") or ""),
                "version": str(details.get("version") or ""),
                "logo": str(details.get("logoUrl") or ""),
                "catalog": str(ext.get("catalog") or ""),
            }
            (target_dir / ".lite_ls_meta.json").write_text(
                json.dumps(meta, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            return {"success": False, "message": f"Extract failed: {exc}", "installDir": ""}

        return {
            "success": True,
            "message": f"Installed {safe_name}",
            "installDir": str(target_dir),
        }

    def list_installed_plugins(self) -> list[dict[str, Any]]:
        if not self.plugins_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir():
                continue
            meta: dict[str, Any] = {}
            for fname in ("plugin.json", ".lite_ls_meta.json"):
                fp = entry / fname
                if fp.is_file():
                    try:
                        loaded = json.loads(fp.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            meta.update(loaded)
                    except Exception:
                        pass
            name = str(meta.get("name") or entry.name)
            cid = str(meta.get("id") or name)
            catalog = str(meta.get("catalog") or (cid.split("/", 1)[0] if "/" in cid else "antigravity-plugins-official"))
            plugin_obj: dict[str, Any] = {
                "name": name,
                "displayName": str(meta.get("displayName") or name),
                "description": str(meta.get("description") or ""),
                "version": str(meta.get("version") or ""),
                "logo": str(meta.get("logo") or ""),
                "path": str(entry),
                "installDir": str(entry),
                "pluginPath": str(entry),
                "marketplace": catalog,
                "enabled": True,
                "installedFrom": {"id": cid, "marketplace": catalog},
            }
            if isinstance(meta.get("author"), dict):
                plugin_obj["author"] = meta["author"]
            if isinstance(meta.get("suggestedPrompts"), list):
                plugin_obj["suggestedPrompts"] = meta["suggestedPrompts"]
            if meta.get("homepage") or meta.get("homepageUrl"):
                plugin_obj["homepageUrl"] = str(meta.get("homepage") or meta.get("homepageUrl"))
            if meta.get("repository") or meta.get("repositoryUrl"):
                plugin_obj["repositoryUrl"] = str(meta.get("repository") or meta.get("repositoryUrl"))
            readme_file = entry / "README.md"
            if readme_file.is_file():
                try:
                    plugin_obj["readme"] = readme_file.read_text(encoding="utf-8", errors="replace")[:16000]
                except OSError:
                    pass
            skills_dir = entry / "skills"
            if skills_dir.is_dir():
                skills_list: list[dict[str, Any]] = []
                for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
                    skills_list.append({
                        "name": skill_md.parent.name,
                        "path": str(skill_md),
                        "uri": skill_md.as_uri(),
                    })
                plugin_obj["skills"] = skills_list
            out.append(plugin_obj)
        return out

    def delete_plugin(self, plugin_id: str) -> bool:
        raw = str(plugin_id or "").strip()
        if not raw or not self.plugins_dir.is_dir():
            return False
        root = self.plugins_dir.resolve()
        # Support either directory path or plugin name.
        candidate = Path(raw).resolve() if os.sep in raw else (root / raw).resolve()
        if not str(candidate).startswith(str(root) + os.sep):
            return False
        if candidate.is_dir():
            shutil.rmtree(candidate)
            return True
        return False
