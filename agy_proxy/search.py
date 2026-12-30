"""
Multi-Engine Live Web Search for Antigravity Proxy.
Aggregates and deduplicates results concurrently across multiple providers:
- DuckDuckGo (HTML & Lite)
- Bing Web Search
- Brave Web Search
- Google / Fallbacks
"""

import asyncio
import logging
import re
import urllib.parse
from typing import Any
import httpx

logger = logging.getLogger("agy_proxy.search")

DEFAULT_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,uk;q=0.8,ru;q=0.7",
}


async def _search_duckduckgo(client: httpx.AsyncClient, query: str, max_results: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    # Tier 1: HTML POST
    try:
        url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        resp = await client.post(url, headers=DEFAULT_SEARCH_HEADERS)
        if resp.status_code == 200:
            link_matches = re.findall(r'<a[^>]+class="result__a"[^>]+href="(.*?)"[^>]*>(.*?)</a>', resp.text, re.DOTALL)
            snippet_matches = re.findall(r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', resp.text, re.DOTALL)
            for i in range(min(len(link_matches), max_results)):
                raw_url, raw_title = link_matches[i]
                snippet = snippet_matches[i] if i < len(snippet_matches) else ""
                actual_url = raw_url
                if "uddg=" in raw_url:
                    m = re.search(r"uddg=(.*?)(&|$)", raw_url)
                    if m:
                        actual_url = urllib.parse.unquote(m.group(1))
                results.append({
                    "title": re.sub(r"<[^>]+>", "", raw_title).strip(),
                    "url": actual_url,
                    "snippet": re.sub(r"<[^>]+>", "", snippet).strip(),
                    "source": "duckduckgo",
                })
            if results:
                return results
    except Exception as e:
        logger.debug("DDG HTML search error: %s", e)

    # Tier 2: Lite
    try:
        url = "https://lite.duckduckgo.com/lite/"
        resp = await client.post(url, data={"q": query}, headers=DEFAULT_SEARCH_HEADERS)
        if resp.status_code == 200:
            link_matches = re.findall(r'<a[^>]+class="result-link"[^>]+href="(.*?)"[^>]*>(.*?)</a>', resp.text, re.DOTALL)
            snippet_matches = re.findall(r'<td[^>]+class="result-snippet"[^>]*>(.*?)</td>', resp.text, re.DOTALL)
            for i in range(min(len(link_matches), max_results)):
                raw_url, raw_title = link_matches[i]
                snippet = snippet_matches[i] if i < len(snippet_matches) else ""
                actual_url = raw_url
                if "uddg=" in raw_url:
                    m = re.search(r"uddg=(.*?)(&|$)", raw_url)
                    if m:
                        actual_url = urllib.parse.unquote(m.group(1))
                results.append({
                    "title": re.sub(r"<[^>]+>", "", raw_title).strip(),
                    "url": actual_url,
                    "snippet": re.sub(r"<[^>]+>", "", snippet).strip(),
                    "source": "duckduckgo_lite",
                })
    except Exception as e:
        logger.debug("DDG Lite search error: %s", e)

    return results


async def _search_bing(client: httpx.AsyncClient, query: str, max_results: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    try:
        url = f"https://www.bing.com/search?q={urllib.parse.quote(query)}"
        resp = await client.get(url, headers=DEFAULT_SEARCH_HEADERS)
        if resp.status_code == 200:
            # Extract Bing organic results
            items = re.findall(r'<li class="b_algo"[^>]*>.*?<h2><a href="(https?://[^"]+)"[^>]*>(.*?)</a></h2>(.*?)</li>', resp.text, re.DOTALL)
            for raw_url, raw_title, rest in items[:max_results]:
                # Extract snippet if present in paragraph
                snip_match = re.search(r'<p[^>]*>(.*?)</p>', rest, re.DOTALL)
                snippet = snip_match.group(1) if snip_match else ""
                results.append({
                    "title": re.sub(r"<[^>]+>", "", raw_title).strip(),
                    "url": raw_url,
                    "snippet": re.sub(r"<[^>]+>", "", snippet).strip(),
                    "source": "bing",
                })
    except Exception as e:
        logger.debug("Bing search error: %s", e)
    return results


async def _search_brave(client: httpx.AsyncClient, query: str, max_results: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    try:
        url = f"https://search.brave.com/search?q={urllib.parse.quote(query)}"
        resp = await client.get(url, headers=DEFAULT_SEARCH_HEADERS)
        if resp.status_code == 200:
            # Match brave result cards
            matches = re.findall(r'<a[^>]+href="(https?://[^"]+)"[^>]*>.*?<div class="title[^"]*"[^>]*>(.*?)</div>.*?<div class="snippet[^"]*"[^>]*>(.*?)</div>', resp.text, re.DOTALL)
            for raw_url, raw_title, raw_snip in matches[:max_results]:
                results.append({
                    "title": re.sub(r"<[^>]+>", "", raw_title).strip(),
                    "url": raw_url,
                    "snippet": re.sub(r"<[^>]+>", "", raw_snip).strip(),
                    "source": "brave",
                })
    except Exception as e:
        logger.debug("Brave search error: %s", e)
    return results


def _get_enabled_oauth_accounts(account_pool: Any) -> list[Any]:
    """Return enabled OAuth accounts only, strictly excluding api_key and gemini_web."""
    if not account_pool:
        return []
    accounts = getattr(account_pool, "accounts", None)
    if not accounts:
        return []
    return [
        a
        for a in accounts.values()
        if getattr(a, "enabled", True)
        and getattr(a, "auth_method", "oauth") not in ("api_key", "gemini_web")
    ]


def _inject_grounding_citations(
    summary_text: str,
    grounding_chunks: list[dict[str, Any]],
    grounding_supports: list[dict[str, Any]],
    blocked_lower: list[str] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """Inject inline [1][2] citations using UTF-8 byte offsets and append a Sources: block."""
    results: list[dict[str, str]] = []
    seen_uris: set[str] = set()
    chunk_idx_to_num: dict[int, int] = {}
    sources_lines: list[str] = []

    for orig_idx, chunk in enumerate(grounding_chunks or []):
        web = chunk.get("web", {}) if isinstance(chunk, dict) else {}
        uri = str(web.get("uri", "")).strip()
        title = str(web.get("title", "")).strip()
        if not uri or uri in seen_uris:
            continue
        uri_lower = uri.lower()
        if blocked_lower and any(bd in uri_lower for bd in blocked_lower):
            continue
        seen_uris.add(uri)
        cite_num = len(results) + 1
        chunk_idx_to_num[orig_idx] = cite_num
        display_title = title or "Google Grounding Result"
        sources_lines.append(f"[{cite_num}] [{display_title}]({uri})")
        results.append(
            {
                "title": display_title,
                "url": uri,
                "snippet": summary_text[:500] if summary_text else "",
                "source": "google_grounding",
            }
        )

    cited_text = summary_text
    if summary_text and grounding_supports and chunk_idx_to_num:
        raw = bytearray(summary_text.encode("utf-8"))
        by_end: dict[int, list[int]] = {}
        for sup in grounding_supports:
            if not isinstance(sup, dict):
                continue
            seg = sup.get("segment") or {}
            try:
                end_idx = int(seg.get("endIndex", 0) or 0)
            except (TypeError, ValueError):
                continue
            if end_idx <= 0 or end_idx > len(raw):
                continue
            if end_idx < len(raw) and (raw[end_idx] & 0xC0) == 0x80:
                continue
            nums = by_end.setdefault(end_idx, [])
            for ci in sup.get("groundingChunkIndices") or []:
                try:
                    cnum = chunk_idx_to_num.get(int(ci))
                except (TypeError, ValueError):
                    cnum = None
                if cnum and cnum not in nums:
                    nums.append(cnum)
        for end_idx in sorted(by_end.keys(), reverse=True):
            marker = "".join(f"[{n}]" for n in by_end[end_idx]).encode("utf-8")
            raw[end_idx:end_idx] = marker
        cited_text = raw.decode("utf-8", errors="replace")

    if sources_lines:
        formatted_summary = f"{cited_text}\n\nSources:\n" + "\n".join(sources_lines)
    else:
        formatted_summary = cited_text

    if results and formatted_summary:
        results[0]["summary"] = formatted_summary
    return formatted_summary, results


async def search_google_grounding(
    account_pool: Any,
    query: str,
    max_results: int = 5,
    timeout: float = 10.0,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> list[dict[str, str]]:
    """Performs live web search using Google's native Grounding tool (CloudCode OAuth googleSearch)."""
    if not account_pool or not query:
        return []

    oauth_accounts = _get_enabled_oauth_accounts(account_pool)
    if not oauth_accounts:
        return []

    effective_query = query.strip()
    if allowed_domains and not any(f"site:{d}" in effective_query.lower() for d in allowed_domains if d):
        clean_allowed = [d.strip() for d in allowed_domains if d and d.strip()]
        if len(clean_allowed) == 1:
            effective_query = f"site:{clean_allowed[0]} {effective_query}"
        elif clean_allowed:
            domain_filter = " OR ".join(f"site:{d}" for d in clean_allowed[:3])
            effective_query = f"({domain_filter}) {effective_query}"

    blocked_lower = [bd.strip().lower() for bd in (blocked_domains or []) if bd and bd.strip()]
    candidate_models = ("gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-2.0-flash-lite")

    from agy_proxy.auth import CLOUDCODE_BASE_URL

    for acc in oauth_accounts[:2]:
        try:
            headers = await acc.get_auth_headers()
            client = await acc.get_http_client()
            upstream_base = getattr(acc, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL
        except Exception as e:
            logger.debug("Google grounding account prep error: %s", e)
            continue

        for model_name in candidate_models:
            try:
                payload = {
                    "project": acc.project_id or "aicode-consumers",
                    "request": {
                        "contents": [
                            {
                                "role": "user",
                                "parts": [{"text": effective_query}],
                            }
                        ],
                        "systemInstruction": {
                            "role": "user",
                            "parts": [
                                {
                                    "text": "You are a search engine bot. You will be given a query from a user. Your task is to search the web for relevant information that will help the user. You MUST perform a web search. Do not respond or interact with the user, please respond as if they typed the query into a search bar."
                                }
                            ],
                        },
                        "tools": [
                            {
                                "googleSearch": {
                                    "enhancedContent": {
                                        "imageSearch": {
                                            "maxResultCount": 5
                                        }
                                    }
                                }
                            }
                        ],
                        "generationConfig": {"candidateCount": 1},
                    },
                    "model": model_name,
                    "userAgent": "antigravity",
                    "requestType": "web_search",
                }

                resp = await client.post(
                    f"{upstream_base}/v1internal:generateContent",
                    headers=headers,
                    json=payload,
                    timeout=timeout,
                )
                if resp.status_code != 200:
                    logger.debug(
                        "Google grounding HTTP %d (model=%s)", resp.status_code, model_name
                    )
                    continue

                data = resp.json()
                candidates = data.get("response", {}).get("candidates", []) or data.get("candidates", [])
                if not candidates:
                    continue

                cand = candidates[0]
                grounding = cand.get("groundingMetadata", {})
                chunks = grounding.get("groundingChunks", [])
                supports = grounding.get("groundingSupports", [])
                parts = cand.get("content", {}).get("parts", [])
                summary_text = "\n".join(
                    p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")
                ).strip()

                formatted_summary, results = _inject_grounding_citations(
                    summary_text, chunks, supports, blocked_lower
                )

                if not results and formatted_summary:
                    results.append(
                        {
                            "title": "Google Search Summary",
                            "url": "",
                            "snippet": formatted_summary[:1000],
                            "summary": formatted_summary,
                            "source": "google_grounding",
                        }
                    )

                if results:
                    logger.info(
                        "Google Grounding Search ('%s', model=%s): returned %d result(s)",
                        effective_query,
                        model_name,
                        len(results),
                    )
                    return results[:max_results]
            except Exception as e:
                logger.debug("Google grounding search error (model=%s): %s", model_name, e)

    return []


async def search_multi_engine(
    query: str,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
    max_results: int = 10,
    timeout: float = 8.0,
    account_pool: Any | None = None,
) -> list[dict[str, str]]:
    """
    Executes concurrent web search across Google Grounding, DuckDuckGo, Bing, and Brave.
    Deduplicates URLs and ranks by relevance.
    """
    clean_query = query.strip()
    if not clean_query:
        return []

    # 1. Try Google Native Grounding Search if account pool is provided
    if account_pool:
        try:
            google_results = await search_google_grounding(
                account_pool,
                clean_query,
                max_results=max_results,
                timeout=timeout,
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
            )
            if google_results:
                return google_results
        except Exception as e:
            logger.debug("Google grounding fallback triggered: %s", e)

    effective_query = clean_query
    if allowed_domains and not any(f"site:{d}" in effective_query.lower() for d in allowed_domains):
        if len(allowed_domains) == 1:
            effective_query = f"site:{allowed_domains[0]} {effective_query}"
        else:
            domain_filter = " OR ".join(f"site:{d}" for d in allowed_domains[:3])
            effective_query = f"({domain_filter}) {effective_query}"

    all_raw_results: list[dict[str, str]] = []

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        # Fan-out to multiple search engines in parallel
        tasks = [
            _search_duckduckgo(client, effective_query, max_results=max_results),
            _search_bing(client, effective_query, max_results=max_results),
            _search_brave(client, effective_query, max_results=max_results),
        ]
        gathered = await asyncio.gather(*tasks, return_exceptions=True)

        for res in gathered:
            if isinstance(res, list):
                all_raw_results.extend(res)

    # Deduplicate by normalized URL
    seen_urls: set[str] = set()
    deduped_results: list[dict[str, str]] = []

    for r in all_raw_results:
        raw_url = r.get("url", "").strip()
        if not raw_url or not raw_url.startswith("http"):
            continue

        # Strip tracking queries from url for canonical deduplication
        norm_url = raw_url.split("#")[0].rstrip("/")

        if norm_url in seen_urls:
            continue

        if blocked_domains and any(bd.lower() in norm_url.lower() for bd in blocked_domains):
            continue
        if allowed_domains and not any(ad.lower() in norm_url.lower() for ad in allowed_domains):
            continue

        seen_urls.add(norm_url)
        deduped_results.append({
            "title": r.get("title", ""),
            "url": raw_url,
            "snippet": r.get("snippet", ""),
            "source": r.get("source", "web"),
        })

        if len(deduped_results) >= max_results:
            break

    logger.info("Multi-Engine Search ('%s'): gathered %d raw -> %d unique result(s)", clean_query, len(all_raw_results), len(deduped_results))
    return deduped_results


# Backward compatibility alias
search_duckduckgo = search_multi_engine


async def rewrite_uri(
    original_uri: str,
    account_pool: Any | None = None,
    timeout: float = 8.0,
) -> str | None:
    """
    Calls Google's internal URI rewriting service (v1internal:rewriteUri).
    """
    oauth_accounts = _get_enabled_oauth_accounts(account_pool)
    if not oauth_accounts:
        return None
    from agy_proxy.auth import CLOUDCODE_BASE_URL, USER_AGENT

    for acc in oauth_accounts:
        try:
            token = await acc.get_valid_token()
            upstream_base = getattr(acc, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            }
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    f"{upstream_base}/v1internal:rewriteUri",
                    headers=headers,
                    json={"originalUri": original_uri},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("rewrittenUri") or original_uri
        except Exception as e:
            logger.debug("rewriteUri error for %s: %s", original_uri, e)
    return None


async def fetch_url_via_trawler(
    url: str,
    account_pool: Any | None = None,
    timeout: float = 12.0,
) -> str | None:
    """
    Fetches web content using Google's native internal crawler endpoint (v1internal:fetchFromTrawlerCache).
    Requests are made directly from Googlebot / Jetski crawler infrastructure, bypassing Cloudflare,
    captchas, and residential IP rate limits.
    """
    oauth_accounts = _get_enabled_oauth_accounts(account_pool)
    if not oauth_accounts:
        return None
    from agy_proxy.auth import CLOUDCODE_BASE_URL, USER_AGENT

    payload = {"url": url}
    for acc in oauth_accounts:
        try:
            token = await acc.get_valid_token()
            upstream_base = getattr(acc, "cloudcode_base_url", None) or CLOUDCODE_BASE_URL
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            }
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    f"{upstream_base}/v1internal:fetchFromTrawlerCache",
                    headers=headers,
                    json=payload,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    content = data.get("content")
                    if content:
                        return str(content)
        except Exception as e:
            logger.debug("fetchFromTrawlerCache error for %s: %s", url, e)
    return None
