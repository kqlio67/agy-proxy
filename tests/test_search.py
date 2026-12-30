"""
Unit tests for the Web Search integration and Claude Code query extraction.
"""

import unittest
from agy_proxy.client import extract_web_search_query
from agy_proxy.models import AnthropicRequest


class TestWebSearchQueryExtraction(unittest.TestCase):
    def test_extract_from_tool_choice(self):
        req = AnthropicRequest(
            model="claude-3-7-sonnet",
            messages=[
                {"role": "user", "content": "Perform a web search for the query: python 3.12 release notes"}
            ],
            tool_choice={"name": "web_search"},
        )
        result = extract_web_search_query(req)
        self.assertIsNotNone(result)
        query, allowed, blocked = result
        self.assertEqual(query, "python 3.12 release notes")
        self.assertEqual(allowed, [])
        self.assertEqual(blocked, [])

    def test_extract_from_tools_list_with_domain_constraints(self):
        req = AnthropicRequest(
            model="claude-3-7-sonnet",
            messages=[
                {"role": "user", "content": "Perform a web search for the query: fastapi tutorial"}
            ],
            tools=[
                {
                    "name": "web_search",
                    "type": "web_search_20250305",
                    "allowed_domains": ["fastapi.tiangolo.com"],
                    "blocked_domains": ["spam.com"],
                }
            ],
        )
        result = extract_web_search_query(req)
        self.assertIsNotNone(result)
        query, allowed, blocked = result
        self.assertEqual(query, "fastapi tutorial")
        self.assertEqual(allowed, ["fastapi.tiangolo.com"])
        self.assertEqual(blocked, ["spam.com"])

    def test_no_web_search_query_when_normal_chat(self):
        req = AnthropicRequest(
            model="claude-3-7-sonnet",
            messages=[
                {"role": "user", "content": "How do I write a binary search in Python?"}
            ],
        )
        result = extract_web_search_query(req)
        self.assertIsNone(result)


class TestTrawlerCacheAndRewriteUri(unittest.IsolatedAsyncioTestCase):
    async def test_trawler_no_pool(self):
        from agy_proxy.search import fetch_url_via_trawler, rewrite_uri
        self.assertIsNone(await fetch_url_via_trawler("https://example.com", None))
        self.assertIsNone(await rewrite_uri("https://example.com", None))


class TestGoogleGroundingOAuthIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_gemini_web_and_api_key_accounts(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from agy_proxy.search import fetch_url_via_trawler, rewrite_uri, search_google_grounding

        captured: list[dict] = []

        class FakeResp:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class FakeClient:
            async def post(self, url, headers=None, json=None, timeout=None):
                captured.append({"url": url, "headers": headers, "json": json})
                summary_text = "Google’s Go 1.24 release summary."
                end_idx = len("Google’s Go 1.24".encode("utf-8"))
                return FakeResp(
                    200,
                    {
                        "response": {
                            "candidates": [
                                {
                                    "content": {"parts": [{"text": summary_text}]},
                                    "groundingMetadata": {
                                        "groundingChunks": [
                                            {"web": {"uri": "https://go.dev/doc/go1.24", "title": "Go 1.24"}},
                                            {"web": {"uri": "https://spam.example/bad", "title": "Spam"}},
                                        ],
                                        "groundingSupports": [
                                            {
                                                "segment": {"endIndex": end_idx},
                                                "groundingChunkIndices": [0, 1],
                                            }
                                        ],
                                    },
                                }
                            ]
                        }
                    },
                )

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        async def _must_not_call(*args, **kwargs):
            raise AssertionError("Non-OAuth account must not be used for Google Grounding / Trawler")

        api_key_acc = SimpleNamespace(
            enabled=True,
            auth_method="api_key",
            get_auth_headers=_must_not_call,
            get_http_client=_must_not_call,
            get_valid_token=_must_not_call,
        )
        web_acc = SimpleNamespace(
            enabled=True,
            auth_method="gemini_web",
            get_auth_headers=_must_not_call,
            get_http_client=_must_not_call,
            get_valid_token=_must_not_call,
        )
        oauth_acc = SimpleNamespace(
            enabled=True,
            auth_method="oauth",
            project_id="aicode-consumers",
            cloudcode_base_url="https://mock.cloudcode.local",
            get_auth_headers=AsyncMock(return_value={"Authorization": "Bearer oauth-tok"}),
            get_http_client=AsyncMock(return_value=FakeClient()),
            get_valid_token=AsyncMock(return_value="oauth-tok"),
        )
        pool = SimpleNamespace(accounts={"k": api_key_acc, "w": web_acc, "o": oauth_acc})

        results = await search_google_grounding(
            pool,
            "go 1.24",
            max_results=5,
            allowed_domains=["go.dev"],
            blocked_domains=["spam.example"],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://go.dev/doc/go1.24")
        self.assertEqual(results[0]["source"], "google_grounding")
        self.assertIn("Google’s Go 1.24[1] release summary.", results[0]["summary"])
        self.assertIn("Sources:\n[1] [Go 1.24](https://go.dev/doc/go1.24)", results[0]["summary"])
        self.assertEqual(captured[0]["json"]["model"], "gemini-3.5-flash-lite")
        self.assertEqual(captured[0]["json"]["request"]["systemInstruction"]["role"], "user")
        self.assertEqual(
            captured[0]["json"]["request"]["tools"][0]["googleSearch"]["enhancedContent"]["imageSearch"]["maxResultCount"],
            5,
        )
        self.assertIn("site:go.dev", captured[0]["json"]["request"]["contents"][0]["parts"][0]["text"])
        self.assertEqual(captured[0]["json"]["requestType"], "web_search")

        # Trawler & rewrite_uri also must exclude api_key and gemini_web
        with patch("agy_proxy.search.httpx.AsyncClient") as mock_http:
            inst = FakeClient()
            async def trawler_post(url, headers=None, json=None, timeout=None):
                if "rewriteUri" in url:
                    return FakeResp(200, {"rewrittenUri": "https://go.dev/rewritten"})
                return FakeResp(200, {"content": "<html><body>Trawler OK</body></html>"})
            inst.post = trawler_post
            mock_http.return_value = inst

            content = await fetch_url_via_trawler("https://go.dev", pool)
            self.assertEqual(content, "<html><body>Trawler OK</body></html>")
            rewritten = await rewrite_uri("https://go.dev/old", pool)
            self.assertEqual(rewritten, "https://go.dev/rewritten")

        # Pool containing ONLY gemini_web / api_key returns empty / None
        non_oauth_pool = SimpleNamespace(accounts={"k": api_key_acc, "w": web_acc})
        self.assertEqual(await search_google_grounding(non_oauth_pool, "go"), [])
        self.assertIsNone(await fetch_url_via_trawler("https://go.dev", non_oauth_pool))
        self.assertIsNone(await rewrite_uri("https://go.dev", non_oauth_pool))


if __name__ == "__main__":
    unittest.main()
