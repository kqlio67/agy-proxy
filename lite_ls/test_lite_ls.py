"""Self-contained tests for the lite_ls prototype."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lite_ls.server import SERVICE_PREFIX, create_app, write_discovery_file


class FakeProxyClient:
    def __init__(self) -> None:
        self.base_url = "http://127.0.0.1:8000"
        self.calls: list[dict[str, Any]] = []

    async def list_models(self) -> list[dict[str, Any]]:
        return [
            {"id": "gemini-2.5-flash", "displayName": "Gemini 2.5 Flash", "ownedBy": "google"},
            {"id": "claude-sonnet-4-6", "displayName": "Claude Sonnet 4.6", "ownedBy": "anthropic"},
        ]

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"model": model, "messages": messages, "temperature": temperature})
        return {
            "choices": [
                {"message": {"role": "assistant", "content": f"Echo from {model}: {messages[-1]['content']}"}}
            ]
        }


def _make_client(*, ui_dir: Path | None = None, use_official_ui: bool = False) -> tuple[TestClient, FakeProxyClient]:
    fake = FakeProxyClient()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        ui_dir=ui_dir,
        use_official_ui=use_official_ui,
        require_auth_bootstrap=False,
    )
    return TestClient(app), fake


def test_health_and_lite_ui() -> None:
    client, _ = _make_client()
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    assert client.get("/lite").status_code == 503
    assert "Official Antigravity Web UI bundle not found" in client.get("/").json()["error"]


def test_official_ui_bundle_and_spa_fallback(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><head></head><body>Official UI</body></html>", encoding="utf-8")
    (tmp_path / "app.js").write_text("console.log('ok');", encoding="utf-8")

    client, _ = _make_client(ui_dir=tmp_path, use_official_ui=True)

    root = client.get("/")
    assert root.status_code == 200
    assert "Official UI" in root.text
    assert "lite-ls-local" in root.text
    assert '"productName": "antigravity"' in root.text

    asset = client.get("/app.js")
    assert asset.status_code == 200
    assert "console.log('ok');" in asset.text

    spa = client.get("/some/deep/route")
    assert spa.status_code == 200
    assert "Official UI" in spa.text


def test_status_auth_models_and_unimplemented_tracking() -> None:
    client, _ = _make_client()

    st = client.post(f"{SERVICE_PREFIX}/GetStatus", json={})
    assert st.status_code == 200
    assert st.json()["binaryRequired"] is False

    au = client.post(f"{SERVICE_PREFIX}/GetAuthStatus", json={})
    assert au.status_code == 200
    assert au.json()["authenticated"] is True
    assert au.json()["authResult"]["hasValidAuth"] is True

    us = client.post(f"{SERVICE_PREFIX}/GetUserStatus", json={})
    assert us.status_code == 200
    assert us.json()["userStatus"]["email"] == "proxy@local"

    models = client.post(f"{SERVICE_PREFIX}/GetAvailableModels", json={})
    assert models.status_code == 200
    assert len(models.json()["models"]) == 2
    assert models.json()["source"] == "agy-proxy"

    missing = client.post(f"{SERVICE_PREFIX}/SomeFutureRpc", json={})
    assert missing.status_code == 501
    assert missing.json()["code"] == "unimplemented"

    other = client.post("/exa.api_server_pb.ApiServerService/GetStatus", json={})
    assert other.status_code == 501

    rpc_map = client.get("/v1/lite/rpc-map").json()
    assert rpc_map["unimplementedHits"]["SomeFutureRpc"] == 1
    assert rpc_map["otherServiceHits"]["exa.api_server_pb.ApiServerService/GetStatus"] == 1
    assert rpc_map["hits"]["GetStatus"] == 1


def test_cascade_lifecycle_and_history() -> None:
    client, fake = _make_client()

    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    assert started.status_code == 200
    cid = started.json()["cascadeId"]

    msg1 = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"cascadeId": cid, "text": "Hello", "sync": True},
    )
    assert msg1.status_code == 200
    assert msg1.json()["reply"] == "Echo from gemini-2.5-flash: Hello"

    msg2 = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"cascadeId": cid, "text": "How are you?", "sync": True},
    )
    assert msg2.status_code == 200
    assert len(fake.calls) == 2
    assert len(fake.calls[1]["messages"]) == 3

    steps = client.post(f"{SERVICE_PREFIX}/GetCascadeTrajectorySteps", json={"cascadeId": cid})
    assert steps.status_code == 200
    assert len(steps.json()["steps"]) == 4

    all_t = client.post(f"{SERVICE_PREFIX}/GetAllCascadeTrajectories", json={})
    assert all_t.status_code == 200
    assert cid in all_t.json()["trajectorySummaries"]

    forked = client.post(
        f"{SERVICE_PREFIX}/ForkConversation",
        json={"sourceCascadeId": cid, "forkAtStepIndex": 1},
    )
    assert forked.status_code == 200
    fork_cid = forked.json()["newCascadeId"]
    fork_steps = client.post(f"{SERVICE_PREFIX}/GetCascadeTrajectorySteps", json={"cascadeId": fork_cid}).json()["steps"]
    assert len(fork_steps) == 2

    # Respect caller-provided cascadeId to avoid duplicate trajectories.
    s_dup1 = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"cascadeId": "custom-123", "model": "gemini-2.5-flash"})
    s_dup2 = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"cascadeId": "custom-123", "model": "gemini-2.5-flash"})
    assert s_dup1.json()["cascadeId"] == "custom-123"
    assert s_dup2.json()["cascadeId"] == "custom-123"

    # Persist read/unread annotations via UpdateConversationAnnotations.
    ann_r = client.post(
        f"{SERVICE_PREFIX}/UpdateConversationAnnotations",
        json={
            "cascadeIds": ["custom-123"],
            "annotations": {"markedAsUnread": False, "lastUserViewTime": "2026-12-21T10:00:00Z"},
            "mergeAnnotations": True,
        },
    )
    assert ann_r.status_code == 200
    all_after = client.post(f"{SERVICE_PREFIX}/GetAllCascadeTrajectories", json={}).json()["trajectorySummaries"]
    assert all_after["custom-123"]["annotations"]["markedAsUnread"] is False
    assert all_after["custom-123"]["annotations"]["lastUserViewTime"] == "2026-12-21T10:00:00Z"

    deleted = client.post(f"{SERVICE_PREFIX}/DeleteCascadeTrajectory", json={"cascadeId": cid})
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.post(f"{SERVICE_PREFIX}/GetCascadeTrajectory", json={"cascadeId": cid}).status_code == 404


def test_connect_get_and_discovery_file(tmp_path: Path) -> None:
    client, _ = _make_client()
    r = client.get(f"{SERVICE_PREFIX}/GetStatus?message=%7B%7D")
    assert r.status_code == 200
    assert r.json()["binaryRequired"] is False

    disc = write_discovery_file(daemon_dir=tmp_path, http_port=45901, csrf_token="tok-123")
    assert disc.name == "hub_45901.json"
    text = disc.read_text(encoding="utf-8")
    assert '"httpPort": 45901' in text
    assert '"csrfToken": "tok-123"' in text


def test_connect_websocket_transport() -> None:
    client, _ = _make_client()
    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "s1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/GetStatus",
            "stream": False,
            "payload": {},
        })
        data_frame = ws.receive_json()
        assert data_frame["streamId"] == "s1"
        assert data_frame["type"] == "data"
        assert data_frame["payload"]["binaryRequired"] is False

        end_frame = ws.receive_json()
        assert end_frame["streamId"] == "s1"
        assert end_frame["type"] == "end"
        assert end_frame["statusCode"] == 200

        ws.send_json({
            "streamId": "s2",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/MissingWsRpc",
            "stream": False,
            "payload": {},
        })
        miss_end = ws.receive_json()
        assert miss_end["streamId"] == "s2"
        assert miss_end["type"] == "end"
        assert miss_end["statusCode"] == 501

        # Verify startup streaming RPCs emit an initial data frame and stay open.
        ws.send_json({
            "streamId": "st1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/SubscribeToNuxes",
            "stream": True,
            "payload": {},
        })
        nux_data = ws.receive_json()
        assert nux_data["streamId"] == "st1"
        assert nux_data["type"] == "data"
        assert nux_data["payload"]["catalogLoaded"] is True
        ws.send_json({"streamId": "st1", "type": "cancel"})

        ws.send_json({
            "streamId": "st2",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/JetboxSubscribeToState",
            "stream": True,
            "payload": {},
        })
        state_data = ws.receive_json()
        assert state_data["streamId"] == "st2"
        assert state_data["type"] == "data"
        assert "appState" in state_data["payload"]
        ws.send_json({"streamId": "st2", "type": "cancel"})

        # Verify HasAuthToken reports signed-in so the UI skips the login screen.
        ws.send_json({
            "streamId": "au1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/HasAuthToken",
            "stream": False,
            "payload": {},
        })
        auth_data = ws.receive_json()
        assert auth_data["type"] == "data"
        assert auth_data["payload"]["hasToken"] is True
        assert ws.receive_json()["statusCode"] == 200

        ws.send_json({
            "streamId": "pu1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/ProjectUpdatesStream",
            "stream": True,
            "payload": {},
        })
        pu_data = ws.receive_json()
        assert pu_data["type"] == "data"
        assert len(pu_data["payload"]["projectList"]["projectIds"]) >= 1
        ws.send_json({"streamId": "pu1", "type": "cancel"})

    rpc_map = client.get("/v1/lite/rpc-map").json()
    assert rpc_map["unimplementedHits"]["MissingWsRpc"] == 1
    assert rpc_map["hits"]["GetStatus"] == 1
    assert rpc_map["hits"]["SubscribeToNuxes"] == 1
    assert rpc_map["hits"]["JetboxSubscribeToState"] == 1
    assert rpc_map["hits"]["HasAuthToken"] == 1
    assert rpc_map["hits"]["ProjectUpdatesStream"] == 1


def test_stream_agent_state_updates_replays_steps() -> None:
    client, _ = _make_client()
    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]
    sent = client.post(f"{SERVICE_PREFIX}/SendUserCascadeMessage", json={"cascadeId": cid, "text": "1+2", "sync": True})
    assert sent.status_code == 200

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "ag1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/StreamAgentStateUpdates",
            "stream": True,
            "payload": {"conversationId": cid},
        })
        frame = ws.receive_json()
        assert frame["type"] == "data"
        update = frame["payload"]["update"]
        assert update["conversationId"] == cid
        assert update["status"] == "CASCADE_RUN_STATUS_IDLE"
        assert update["fullyIdle"] is True
        steps_update = update["mainTrajectoryUpdate"]["stepsUpdate"]
        assert steps_update["totalLength"] == 2
        assert steps_update["steps"][0]["userInput"]["userResponse"] == "1+2"
        assert "Echo from gemini-2.5-flash: 1+2" in steps_update["steps"][1]["plannerResponse"]["response"]
        ws.send_json({"streamId": "ag1", "type": "cancel"})


def test_grouped_models_thinking_levels_and_enum_resolution() -> None:
    class GroupingProxyClient(FakeProxyClient):
        async def list_models(self) -> list[dict[str, Any]]:
            return [
                {"id": "gemini-helium-low", "displayName": "Gemini Helium (Low)", "ownedBy": "antigravity"},
                {"id": "gemini-helium-medium", "displayName": "Gemini Helium (Medium)", "ownedBy": "antigravity"},
                {"id": "gemini-helium-high", "displayName": "Gemini Helium (High)", "ownedBy": "antigravity"},
                {"id": "gemini-helium-xhigh", "displayName": "Gemini Helium (XHigh)", "ownedBy": "antigravity"},
                {"id": "anthropic/gemini-helium-high", "displayName": "Gemini Helium (High)", "ownedBy": "antigravity"},
                {"id": "claude-opus-5-5", "displayName": "Claude Opus 5.5 (Thinking)", "ownedBy": "antigravity"},
                {"id": "claude-opus-5-5-low", "displayName": "Claude Opus 5.5 (Low)", "ownedBy": "antigravity"},
                {"id": "claude-opus-5-5-medium", "displayName": "Claude Opus 5.5 (Medium)", "ownedBy": "antigravity"},
                {"id": "claude-opus-5-5-high", "displayName": "Claude Opus 5.5 (High)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-web-low", "displayName": "Gemini 4 Neon Low (Web)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-web-medium", "displayName": "Gemini 4 Neon Medium (Web Thinking)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-web-high", "displayName": "Gemini 4 Neon High (Web Thinking)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-spark", "displayName": "Gemini 4 Neon Spark (Web Agent)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-low", "displayName": "Gemini 4 Neon (Low)", "ownedBy": "antigravity"},
                {"id": "gemini-4-neon-high", "displayName": "Gemini 4 Neon (High)", "ownedBy": "antigravity"},
                {"id": "gemini-nano-banana-3", "displayName": "Nano Banana 3", "ownedBy": "antigravity"},
                {"id": "sep-default", "displayName": "── Default ──────────", "ownedBy": "antigravity"},
            ]

    fake = GroupingProxyClient()
    app = create_app(db_path=":memory:", proxy_client=fake, use_official_ui=False, require_auth_bootstrap=False)  # type: ignore[arg-type]
    client = TestClient(app)

    us = client.post(f"{SERVICE_PREFIX}/GetUserStatus", json={}).json()
    cascade = us["userStatus"]["cascadeModelConfigData"]
    grouped = cascade["groupedModels"]

    assert "gemini-helium" in grouped
    assert grouped["gemini-helium"]["defaultThinkingSuffix"] == "medium"
    assert [x["thinkingSuffix"] for x in grouped["gemini-helium"]["supportedThinkingLevels"]] == [
        "low", "medium", "high", "xhigh"
    ]
    assert grouped["claude-opus-5-5"]["displayName"] == "Claude Opus 5.5"
    # Native Default Gemini 4 Neon should NOT include spark.
    assert "spark" not in [x["thinkingSuffix"] for x in grouped["gemini-4-neon"]["supportedThinkingLevels"]]
    # Web group should exist separately.
    group_names = [g["groupName"] for g in cascade["clientModelSorts"][0]["groups"]]
    assert "Default" in group_names
    assert "Web" in group_names

    # Every variant modelId matches groupedModels[key] + "-" + thinkingSuffix, and enums are unique.
    by_id = {c["modelId"]: c for c in cascade["clientModelConfigs"]}
    assert "sep-default" not in by_id
    assert "gemini-helium-medium" in by_id
    assert by_id["gemini-helium-medium"]["tagTitle"] == "New"
    enums = [c["modelOrAlias"]["model"] for c in cascade["clientModelConfigs"]]
    assert len(enums) == len(set(enums))

    # Selecting the UI placeholder enum resolves back to the real agy-proxy model ID.
    chosen_enum = by_id["gemini-helium-high"]["modelOrAlias"]["model"]
    resp = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"model": chosen_enum, "text": "test", "sync": True},
    )
    assert resp.status_code == 200
    assert resp.json()["model"] == "gemini-helium-high"
    assert fake.calls[-1]["model"] == "gemini-helium-high"


def test_summaries_stream_live_update_and_delete() -> None:
    client, _ = _make_client()
    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "sum1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/JetboxSubscribeToSummaries",
            "stream": True,
            "payload": {},
        })
        snap = ws.receive_json()
        assert snap["streamId"] == "sum1"
        assert snap["type"] == "data"
        assert cid in snap["payload"]["updates"]
        assert snap["payload"]["updates"][cid]["source"] == "CORTEX_TRAJECTORY_SOURCE_JETBOX"

        # Rename via JetboxWriteSummary -> live update pushed on stream.
        wr = client.post(
            f"{SERVICE_PREFIX}/JetboxWriteSummary",
            json={"cascadeId": cid, "summary": {"summary": "My chat"}},
        )
        assert wr.status_code == 200
        upd = ws.receive_json()
        assert upd["payload"]["updates"][cid]["summary"] == "My chat"

        # Delete via JetboxDeleteSummary -> live delete pushed on stream.
        dl = client.post(f"{SERVICE_PREFIX}/JetboxDeleteSummary", json={"cascadeId": cid})
        assert dl.status_code == 200
        rem = ws.receive_json()
        assert cid in rem["payload"]["deletes"]

        ws.send_json({"streamId": "sum1", "type": "cancel"})


def test_static_asset_pregzip_and_etag_304(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><head></head><body>UI</body></html>", encoding="utf-8")
    (tmp_path / "main.js").write_text(
        "var x = Qf(J.UserStatusSchema,a,b.payload);" + ("a" * 2000),
        encoding="utf-8",
    )

    client, _ = _make_client(ui_dir=tmp_path, use_official_ui=True)
    r1 = client.get("/main.js", headers={"Accept-Encoding": "gzip"})
    assert r1.status_code == 200
    assert "Qf(J.UserStatusSchema,a,b.payload)" not in r1.text
    assert "cascadeModelConfigData?.clientModelConfigs?.length" in r1.text
    etag = r1.headers.get("etag")
    assert etag
    assert r1.headers.get("cache-control") == "public, max-age=3600"

    r2 = client.get("/main.js", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
    assert r2.status_code == 304


def test_streaming_chat_with_thinking_deltas() -> None:
    class StreamingFakeProxy(FakeProxyClient):
        async def stream_chat_completion(
            self,
            *,
            model: str,
            messages: list[dict[str, str]],
            temperature: float | None = None,
        ):
            self.calls.append({"model": model, "messages": messages, "stream": True})
            yield ("", "Thinking...")
            yield ("Hello", "")

    fake = StreamingFakeProxy()
    app = create_app(db_path=":memory:", proxy_client=fake, use_official_ui=False, require_auth_bootstrap=False)  # type: ignore[arg-type]
    client = TestClient(app)

    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]

    resp = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"cascadeId": cid, "text": "Hi", "sync": True},
    )
    assert resp.status_code == 200
    assert resp.json()["reply"] == "Hello"
    assert resp.json()["assistantStep"]["metadata"]["thinking"] == "Thinking..."

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "ag2",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/StreamAgentStateUpdates",
            "stream": True,
            "payload": {"conversationId": cid},
        })
        frame = ws.receive_json()
        steps = frame["payload"]["update"]["mainTrajectoryUpdate"]["stepsUpdate"]["steps"]
        assert steps[1]["status"] == "CORTEX_STEP_STATUS_DONE"
        assert steps[1]["plannerResponse"]["response"] == "Hello"
        assert steps[1]["plannerResponse"]["thinking"] == "Thinking..."
        ws.send_json({"streamId": "ag2", "type": "cancel"})


def test_agent_tool_calling_loop_and_workspace_rpcs(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Always be concise.", encoding="utf-8")
    (tmp_path / ".agents" / "workflows").mkdir(parents=True)
    (tmp_path / ".agents" / "workflows" / "deploy.md").write_text("# deploy", encoding="utf-8")

    class ToolCallingFakeProxy(FakeProxyClient):
        def __init__(self) -> None:
            super().__init__()
            self.turn = 0

        async def chat_completion_with_tools(
            self,
            *,
            model: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            tool_choice: str = "auto",
            temperature: float | None = None,
        ) -> dict[str, Any]:
            self.turn += 1
            self.calls.append({"model": model, "turn": self.turn, "msg_count": len(messages)})
            if self.turn == 1:
                return {
                    "content": "Creating file.",
                    "thinking": "Need to write hello.txt",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": '{"path": "hello.txt", "content": "hello agent"}',
                            },
                        }
                    ],
                }
            if self.turn == 2:
                return {
                    "content": "",
                    "thinking": "",
                    "tool_calls": [
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path": "hello.txt"}',
                            },
                        }
                    ],
                }
            assert any("hello agent" in str(m.get("content") or "") for m in messages if m.get("role") == "tool")
            return {"content": "Done, hello.txt contains 'hello agent'.", "thinking": "", "tool_calls": []}

    fake = ToolCallingFakeProxy()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        agent_mode=True,
        require_auth_bootstrap=False,
    )
    client = TestClient(app)

    # Workspace RPCs
    assert client.post(f"{SERVICE_PREFIX}/ListProjects", json={}).json()["projectIds"] == [tmp_path.name]
    read_p = client.post(f"{SERVICE_PREFIX}/ReadProjects", json={"ids": [tmp_path.name, "missing-proj"]}).json()
    assert [p["id"] for p in read_p["projects"]] == [tmp_path.name]
    assert read_p["notFoundIds"] == ["missing-proj"]
    plain_folder = client.post(
        f"{SERVICE_PREFIX}/ResolveFolder", json={"folderUri": tmp_path.as_uri()}
    ).json()
    assert plain_folder == {"resourceType": 4, "vcsType": 0}
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    git_folder = client.post(
        f"{SERVICE_PREFIX}/ResolveFolder", json={"folderUri": tmp_path.as_uri()}
    ).json()
    assert git_folder == {"resourceType": 2, "vcsType": 4}
    rd = client.post(f"{SERVICE_PREFIX}/ReadDir", json={"uri": tmp_path.as_uri()}).json()
    assert any(e["uri"].endswith("AGENTS.md") and e["fileType"] == 1 for e in rd["entries"])
    assert any(e["uri"].endswith(".git") and e["fileType"] == 2 for e in rd["entries"])
    st = client.post(f"{SERVICE_PREFIX}/StatUri", json={"uri": (tmp_path / "AGENTS.md").as_uri()}).json()
    assert st["type"] == 1
    repo_infos = client.post(
        f"{SERVICE_PREFIX}/GetRepoInfos", json={"repoUris": [tmp_path.as_uri()]}
    ).json()
    assert len(repo_infos["repos"]) == 1
    assert repo_infos["repos"][0]["name"] == tmp_path.name
    assert isinstance(repo_infos["repos"][0]["branches"], list)
    rules = client.post(f"{SERVICE_PREFIX}/GetAllRules", json={}).json()["rules"]
    assert any(r["name"] == "AGENTS.md" for r in rules)
    wfs = client.post(f"{SERVICE_PREFIX}/GetAllWorkflows", json={}).json()["workflows"]
    assert any(w["name"] == "deploy" for w in wfs)
    cmds = client.post(f"{SERVICE_PREFIX}/GetSlashCommands", json={}).json()["commands"]
    cmd_names = [c["info"]["name"] for c in cmds]
    assert "goal" in cmd_names
    assert "plan" in cmd_names
    assert "teamwork" in cmd_names
    assert "deploy" in cmd_names
    assert all(c["info"]["type"] in (1, 2) for c in cmds)
    assert "appState" in client.post(f"{SERVICE_PREFIX}/JetboxReadAppState", json={}).json()
    assert "userConfig" in client.post(f"{SERVICE_PREFIX}/JetboxReadUserConfig", json={}).json()
    assert client.post(f"{SERVICE_PREFIX}/GetTokenBase", json={}).status_code == 200
    assert client.post(f"{SERVICE_PREFIX}/ListPluginPermissionGrants", json={}).json() == {"grants": []}
    assert "response" in client.post(f"{SERVICE_PREFIX}/GetLoadCodeAssist", json={}).json()
    assert client.post(f"{SERVICE_PREFIX}/ListBackgroundTasks", json={}).json() == {"tasks": []}
    assert isinstance(client.post(f"{SERVICE_PREFIX}/GetAllPlugins", json={}).json()["plugins"], list)

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "vcs1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/WatchVersionControlState",
            "stream": True,
            "payload": {"workspaceUri": tmp_path.as_uri(), "conversationId": "c1"},
        })
        vcs_frame = ws.receive_json()
        assert vcs_frame["type"] == "data"
        assert vcs_frame["payload"]["state"]["vcsType"] == 0
        assert vcs_frame["payload"]["environmentState"] == 2
        ws.send_json({"streamId": "vcs1", "type": "cancel"})

    # Run agent turn with write_file -> read_file -> final response
    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]
    sent = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"cascadeId": cid, "text": "Create hello.txt and read it", "sync": True},
    )
    assert sent.status_code == 200
    body = sent.json()
    assert "hello agent" in body["reply"]
    assert [e["name"] for e in body["toolEvents"]] == ["write_file", "read_file"]
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "hello agent"

    # Verify CortexStep payloads are replayed on StreamAgentStateUpdates
    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "ag_tools",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/StreamAgentStateUpdates",
            "stream": True,
            "payload": {"conversationId": cid},
        })
        frame = ws.receive_json()
        steps = frame["payload"]["update"]["mainTrajectoryUpdate"]["stepsUpdate"]["steps"]
        step_types = [s["type"] for s in steps]
        assert "CORTEX_STEP_TYPE_CODE_ACTION" in step_types
        assert "CORTEX_STEP_TYPE_VIEW_FILE" in step_types
        ws.send_json({"streamId": "ag_tools", "type": "cancel"})


def test_marketplace_response_schema() -> None:
    import asyncio
    from lite_ls.marketplace import MarketplaceClient

    mc = MarketplaceClient()
    mc._extensions_cache = [
        {
            "id": "antigravity-plugins-official/plugin/firebase",
            "catalog": "antigravity-plugins-official",
            "name": "firebase",
            "details": {
                "displayName": "Firebase",
                "description": "Firebase tools",
                "version": "1.0.0",
                "logoUrl": "https://example.com/logo.svg",
                "authorName": "Google",
            },
            "metrics": {"enabledUserCount": "100", "installCount": "50"},
        },
        {
            "id": "antigravity-plugins-partners/plugin/notion",
            "catalog": "antigravity-plugins-partners",
            "name": "notion",
            "details": {
                "displayName": "Notion",
                "description": "Notion MCP",
                "version": "0.1.0",
                "logoUrl": "https://example.com/notion.svg",
                "authorName": "Notion Labs",
            },
            "metrics": {"enabledUserCount": "80", "installCount": "40"},
        },
    ]
    mc._extensions_cache_ts = 1e18

    feat = asyncio.run(mc.get_featured())
    assert len(feat["customizations"]) == 2
    assert feat["featured"][0]["eyebrow"] == "Popular"
    assert len(feat["featured"][0]["memberIds"]) == 2

    res = asyncio.run(mc.search(""))
    assert len(res["customizations"]) == 2
    assert res["customizations"][0]["displayName"] == "Firebase"
    assert res["customizations"][0]["logo"] == "https://example.com/logo.svg"
    assert res["customizations"][0]["author"] == {"name": "Google"}
    assert [g["id"] for g in res["groups"]] == ["official", "partners"]

    filtered = asyncio.run(mc.search("", group_id="partners"))
    assert [c["id"] for c in filtered["customizations"]] == ["antigravity-plugins-partners/plugin/notion"]


def test_automations_sidecar_lifecycle_and_cron() -> None:
    from datetime import datetime, timezone
    from lite_ls.automations import cron_matches

    assert cron_matches("*/5 * * * *", datetime(2026, 12, 21, 9, 15, tzinfo=timezone.utc)) is True
    assert cron_matches("*/5 * * * *", datetime(2026, 12, 21, 9, 17, tzinfo=timezone.utc)) is False
    assert cron_matches("0 9 * * 1-5", datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)) is True  # Monday

    client, fake = _make_client()
    srv_cfg = client.post(f"{SERVICE_PREFIX}/GetServerConfiguration", json={}).json()
    assert srv_cfg["config"]["sidecars"]["enabled"] is True

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "sc1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/SubscribeToSidecars",
            "stream": True,
            "payload": {},
        })
        init = ws.receive_json()
        assert init["type"] == "data"
        assert init["payload"]["sidecars"] == []

        # Create automation (action 5)
        cr = client.post(
            f"{SERVICE_PREFIX}/ManageSidecar",
            json={
                "sidecarId": "daily-check",
                "action": 5,
                "config": {"displayName": "Daily Check", "prompt": "Say hello"},
                "projectId": "demo",
            },
        )
        assert cr.status_code == 200
        upd = ws.receive_json()
        assert len(upd["payload"]["sidecars"]) == 1
        assert upd["payload"]["sidecars"][0]["sidecarId"] == "daily-check"

        # Disable (action 1) & enable (action 2)
        client.post(f"{SERVICE_PREFIX}/ManageSidecar", json={"sidecarId": "daily-check", "action": 1})
        upd_dis = ws.receive_json()
        assert upd_dis["payload"]["sidecars"][0]["userConfig"]["enabled"] is False

        client.post(f"{SERVICE_PREFIX}/ManageSidecar", json={"sidecarId": "daily-check", "action": 2})
        upd_en = ws.receive_json()
        assert upd_en["payload"]["sidecars"][0]["userConfig"]["enabled"] is True

        # Trigger run now (action 10)
        run_r = client.post(f"{SERVICE_PREFIX}/ManageSidecar", json={"sidecarId": "daily-check", "action": 10})
        assert run_r.status_code == 200
        assert run_r.json()["ok"] is True

        events = client.post(f"{SERVICE_PREFIX}/GetSidecarEvents", json={"sidecarId": "daily-check"}).json()["events"]
        assert any(e["kind"] == "started" for e in events)
        assert any(e["kind"] == "created" for e in events)

        # Delete (action 3)
        dl = client.post(f"{SERVICE_PREFIX}/ManageSidecar", json={"sidecarId": "daily-check", "action": 3})
        assert dl.json()["deleted"] is True
        ws.send_json({"streamId": "sc1", "type": "cancel"})

    assert len(fake.calls) >= 1


def test_local_subagents_invoke_send_message_and_manage() -> None:
    class SubagentFakeProxy(FakeProxyClient):
        async def chat_completion_with_tools(
            self,
            *,
            model: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            tool_choice: str = "auto",
            temperature: float | None = None,
        ) -> dict[str, Any]:
            tool_names = {t["function"]["name"] for t in tools}
            # Child subagent does NOT get invoke_subagent (no infinite nesting).
            if "invoke_subagent" not in tool_names:
                last_user = next(
                    (str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"),
                    "",
                )
                return {
                    "content": f"Subagent reply to: {last_user}",
                    "thinking": "",
                    "tool_calls": [],
                }

            tool_msgs = [str(m.get("content") or "") for m in messages if m.get("role") == "tool"]
            if not tool_msgs:
                return {
                    "content": "Launching subagent",
                    "thinking": "",
                    "tool_calls": [
                        {
                            "id": "tc_sub_1",
                            "type": "function",
                            "function": {
                                "name": "invoke_subagent",
                                "arguments": '{"role": "Helper", "prompt": "check status"}',
                            },
                        }
                    ],
                }
            if len(tool_msgs) == 1:
                return {
                    "content": "",
                    "thinking": "",
                    "tool_calls": [
                        {
                            "id": "tc_sub_2",
                            "type": "function",
                            "function": {
                                "name": "manage_subagents",
                                "arguments": '{"action": "list"}',
                            },
                        }
                    ],
                }
            return {
                "content": f"Parent done. Saw subagent output: {tool_msgs[0]}",
                "thinking": "",
                "tool_calls": [],
            }

    fake = SubagentFakeProxy()
    app = create_app(db_path=":memory:", proxy_client=fake, use_official_ui=False, agent_mode=True, require_auth_bootstrap=False)  # type: ignore[arg-type]
    client = TestClient(app)

    started = client.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]
    resp = client.post(
        f"{SERVICE_PREFIX}/SendUserCascadeMessage",
        json={"cascadeId": cid, "text": "Delegate this task", "sync": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "Subagent reply to: check status" in body["reply"]
    assert [e["name"] for e in body["toolEvents"]] == ["invoke_subagent", "manage_subagents"]

    all_trajs = client.post(f"{SERVICE_PREFIX}/GetAllCascadeTrajectories", json={}).json()["trajectories"]
    sub_trajs = [t for t in all_trajs if (t.get("metadata") or {}).get("parentCascadeId") == cid]
    assert len(sub_trajs) == 1
    assert sub_trajs[0]["metadata"]["role"] == "Helper"


def test_phase1_auth_mint_csrf_and_electron_cli() -> None:
    import subprocess
    import sys

    # --stamp must print Built at CL: 0 and exit 0 immediately.
    stamp = subprocess.run(
        [sys.executable, "-m", "lite_ls.server", "--stamp"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert stamp.returncode == 0
    assert "Built at CL: 0" in stamp.stdout

    # Auth bootstrap enforcement on POST /auth/mint and RPCs.
    fake = FakeProxyClient()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        csrf_token="secret-csrf",
        require_auth_bootstrap=True,
    )
    client = TestClient(app)

    assert client.post("/auth/mint", json={}).status_code == 403
    assert client.post(f"{SERVICE_PREFIX}/GetStatus", json={}).status_code == 403

    mint = client.post("/auth/mint", json={}, headers={"x-codeium-csrf-token": "secret-csrf"})
    assert mint.status_code == 200
    bt = mint.json()["bootstrapToken"]
    assert isinstance(bt, str) and len(bt) >= 16

    # Either CSRF token or minted bootstrapToken authenticates RPCs.
    assert (
        client.post(f"{SERVICE_PREFIX}/GetStatus", json={}, headers={"x-codeium-csrf-token": "secret-csrf"}).status_code
        == 200
    )
    mendel_resp = client.post(
        f"{SERVICE_PREFIX}/GetMendelFlags", json={}, headers={"Authorization": f"Bearer {bt}"}
    )
    assert mendel_resp.status_code == 200
    exps = mendel_resp.json()["experimentConfig"]["experiments"]
    assert isinstance(exps, list)
    assert any(e.get("keyString") == "enable-remote-3p-marketplace" for e in exps)


def test_phase1_ephemeral_port_readiness_and_exit() -> None:
    import os
    import re
    import subprocess
    import sys
    import httpx

    env = dict(os.environ)
    env["ANTIGRAVITY_SERVER_CSRF_TOKEN"] = "ephemeral-csrf-test"
    env["AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lite_ls.server",
            "--standalone",
            "--override_ide_name",
            "antigravity",
            "--subclient_type",
            "hub",
            "--override_ide_version",
            "2.42.0",
            "--override_user_agent_name",
            "antigravity",
            "--https_server_port",
            "0",
            "--http_server_port",
            "0",
            "--app_data_dir",
            "antigravity",
            "--api_server_url",
            "https://generativelanguage.googleapis.com",
            "--cloud_code_endpoint",
            "https://daily-cloudcode-pa.googleapis.com",
            "--enable_sidecars",
            "--unknown_future_flag",
            "--lite-only",
            "--db",
            ":memory:",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    try:
        port = None
        assert proc.stdout is not None
        for _ in range(80):
            line = proc.stdout.readline()
            if not line:
                break
            m = re.search(r"listening on \w+ port at (\d+) for HTTP\b(?!S)", line, re.I)
            if m:
                port = int(m.group(1))
                break
        assert port is not None and port > 0

        headers = {"x-codeium-csrf-token": "ephemeral-csrf-test"}
        r_mint = httpx.post(f"http://127.0.0.1:{port}/auth/mint", json={}, headers=headers, timeout=5.0)
        assert r_mint.status_code == 200
        assert r_mint.json()["bootstrapToken"]

        r_sc = httpx.post(
            f"http://127.0.0.1:{port}{SERVICE_PREFIX}/GetSidecars",
            json={},
            headers=headers,
            timeout=5.0,
        )
        assert r_sc.status_code == 200
        assert r_sc.json() == {"sidecars": []}

        r_exit = httpx.post(
            f"http://127.0.0.1:{port}{SERVICE_PREFIX}/Exit",
            json={},
            headers=headers,
            timeout=5.0,
        )
        assert r_exit.status_code == 200
        proc.wait(timeout=5.0)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_phase2_persistence_state_stream_async_send_and_tool_replay(tmp_path: Path) -> None:
    db_file = tmp_path / "lite_ls.sqlite3"
    fake = FakeProxyClient()
    app1 = create_app(
        db_path=db_file,
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    c1 = TestClient(app1)

    # Persist settings, userConfig, permissions, and appState
    c1.post(f"{SERVICE_PREFIX}/SetUserSettings", json={"userSettings": {"theme": "dark"}})
    c1.post(f"{SERVICE_PREFIX}/UpdatePermissionSettings", json={"settings": {"autoRun": False}})
    c1.post(f"{SERVICE_PREFIX}/JetboxWriteUserConfig", json={"userConfig": {"fontSize": 14}})
    c1.post(f"{SERVICE_PREFIX}/CreateProject", json={"id": "proj-1", "name": "Proj 1", "path": str(tmp_path)})

    # Live broadcast on JetboxSubscribeToState
    with c1.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "st_live",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/JetboxSubscribeToState",
            "stream": True,
            "payload": {},
        })
        init_frame = ws.receive_json()
        assert init_frame["type"] == "data"
        c1.post(f"{SERVICE_PREFIX}/JetboxWriteState", json={"appState": {"sidebarOpen": False}})
        upd_frame = ws.receive_json()
        assert upd_frame["payload"]["appState"]["sidebarOpen"] is False
        ws.send_json({"streamId": "st_live", "type": "cancel"})

    # Reload from same SQLite DB and verify persistence
    app2 = create_app(
        db_path=db_file,
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    c2 = TestClient(app2)
    assert c2.post(f"{SERVICE_PREFIX}/GetUserSettings", json={}).json()["userSettings"]["theme"] == "dark"
    assert c2.post(f"{SERVICE_PREFIX}/GetPermissionSettings", json={}).json()["settings"]["autoRun"] is False
    assert c2.post(f"{SERVICE_PREFIX}/JetboxReadUserConfig", json={}).json()["userConfig"]["fontSize"] == 14
    assert c2.post(f"{SERVICE_PREFIX}/JetboxReadAppState", json={}).json()["appState"]["sidebarOpen"] is False
    assert "proj-1" in c2.post(f"{SERVICE_PREFIX}/ListProjects", json={}).json()["projectIds"]

    # Workspace file RPCs
    w = c2.post(f"{SERVICE_PREFIX}/WriteFile", json={"path": "notes/a.txt", "content": "hello world"})
    assert w.status_code == 200
    r = c2.post(f"{SERVICE_PREFIX}/ReadFile", json={"path": "notes/a.txt"})
    assert r.status_code == 200 and r.json()["content"] == "hello world"
    assert c2.post(f"{SERVICE_PREFIX}/CreateDirectory", json={"path": "notes/sub"}).status_code == 200
    assert "notes/a.txt" in c2.post(f"{SERVICE_PREFIX}/SearchFiles", json={"pattern": "**/*.txt"}).json()["files"]
    assert c2.post(f"{SERVICE_PREFIX}/SearchCode", json={"query": "hello world"}).json()["totalResults"] >= 1
    assert c2.post(f"{SERVICE_PREFIX}/DeleteFileOrDirectory", json={"path": "notes/a.txt"}).json()["deleted"] is True

    # Non-blocking async SendUserCascadeMessage
    started = c2.post(f"{SERVICE_PREFIX}/StartCascade", json={"model": "gemini-2.5-flash"})
    cid = started.json()["cascadeId"]
    sent_async = c2.post(f"{SERVICE_PREFIX}/SendUserCascadeMessage", json={"cascadeId": cid, "text": "async hi"})
    assert sent_async.status_code == 200
    assert sent_async.json()["status"] == "CASCADE_RUN_STATUS_RUNNING"
    assert sent_async.json()["queued"] is True

    # Wait briefly via WS stream for completion
    with c2.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "ag_async",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/StreamAgentStateUpdates",
            "stream": True,
            "payload": {"conversationId": cid},
        })
        last_status = ""
        for _ in range(10):
            frame = ws.receive_json()
            last_status = frame["payload"]["update"]["status"]
            if last_status == "CASCADE_RUN_STATUS_IDLE":
                break
        assert last_status == "CASCADE_RUN_STATUS_IDLE"
        ws.send_json({"streamId": "ag_async", "type": "cancel"})

    # Revert preview & revert step
    prev = c2.post(f"{SERVICE_PREFIX}/GetRevertPreview", json={"cascadeId": cid, "stepIndex": 0}).json()
    assert prev["stepsToRemove"] >= 1
    rev = c2.post(f"{SERVICE_PREFIX}/RevertToCascadeStep", json={"cascadeId": cid, "stepIndex": 0}).json()
    assert rev["removedSteps"] >= 1
    steps_after = c2.post(f"{SERVICE_PREFIX}/GetCascadeTrajectorySteps", json={"cascadeId": cid}).json()["steps"]
    assert len(steps_after) == 1

    # Verify multi-turn tool call/result replay in LLM messages
    store = app2.state.store
    replay_cid = "tool-replay-test"
    store.create_trajectory(cascade_id=replay_cid, model="gemini-2.5-flash")
    store.append_step(replay_cid, role="user", step_type="STEP_TYPE_USER_INPUT", content="read x.txt")
    store.append_step(
        replay_cid,
        role="assistant",
        step_type="STEP_TYPE_PLANNER_RESPONSE",
        content="",
        metadata={"toolCalls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
    )
    store.append_step(
        replay_cid,
        role="tool",
        step_type="CORTEX_STEP_TYPE_VIEW_FILE",
        content="file contents here",
        metadata={"toolCallId": "c1", "toolName": "read_file"},
    )
    c2.post(f"{SERVICE_PREFIX}/SendUserCascadeMessage", json={"cascadeId": replay_cid, "text": "summarize", "sync": True})
    sent_msgs = fake.calls[-1]["messages"]
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "c1" for m in sent_msgs)
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in sent_msgs)


def test_pty_terminal_and_git_vcs_rpcs(tmp_path: Path) -> None:
    import subprocess

    # Initialize a real git repo in tmp_path
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("v1\n", encoding="utf-8")

    fake = FakeProxyClient()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    client = TestClient(app)

    # Git stage / commit / unstage / discard RPCs
    staged = client.post(f"{SERVICE_PREFIX}/GitStage", json={"paths": ["f.txt"]}).json()
    assert staged["ok"] is True
    assert "f.txt" in staged["state"]["staged"]

    committed = client.post(f"{SERVICE_PREFIX}/GitCommit", json={"message": "init"}).json()
    assert committed["ok"] is True

    (tmp_path / "f.txt").write_text("v2\n", encoding="utf-8")
    discarded = client.post(f"{SERVICE_PREFIX}/GitDiscard", json={"paths": ["f.txt"]}).json()
    assert discarded["ok"] is True
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "v1\n"

    # Real PTY terminal create / input / resize / stream / close
    ct = client.post(f"{SERVICE_PREFIX}/CreateTerminal", json={"cols": 80, "rows": 24}).json()
    tid = ct["terminal"]["terminalId"]
    assert ct["terminal"]["pid"] > 0
    assert client.post(f"{SERVICE_PREFIX}/ResizeTerminal", json={"terminalId": tid, "cols": 100, "rows": 30}).json()["ok"] is True
    assert client.post(f"{SERVICE_PREFIX}/SendTerminalInput", json={"terminalId": tid, "data": "echo PTY_OK\n"}).json()["ok"] is True
    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "term_s",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/StreamTerminalOutput",
            "stream": True,
            "payload": {"terminalId": tid},
        })
        import base64
        collected = ""
        for _ in range(15):
            frame = ws.receive_json()
            if frame.get("type") == "data":
                payload = frame["payload"]
                if "output" in payload:
                    collected += base64.b64decode(payload["output"]).decode("utf-8", errors="replace")
                elif "data" in payload:
                    collected += payload["data"]
                if "PTY_OK" in collected:
                    break
        assert "PTY_OK" in collected
        ws.send_json({"streamId": "term_s", "type": "cancel"})
    assert client.post(f"{SERVICE_PREFIX}/CloseTerminal", json={"terminalId": tid}).json()["closed"] is True


def test_quota_fallback_ws_auth_approval_and_launcher(tmp_path: Path) -> None:
    import asyncio
    import subprocess
    import httpx
    import pytest
    from starlette.websockets import WebSocketDisconnect
    from lite_ls.proxy_client import ProxyClient

    # 1. ProxyClient HTTP 429 formatting & soft fallback when proxy unreachable
    req = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    resp_429 = httpx.Response(429, headers={"Retry-After": "12"}, json={"error": {"message": "slow down"}}, request=req)
    err = ProxyClient._format_http_error(resp_429)
    assert "429" in str(err) and "12s" in str(err) and "slow down" in str(err)

    pc = ProxyClient(base_url="http://127.0.0.1:9")
    quota_res = asyncio.run(pc.get_quota_summary())
    assert quota_res["available"] is False
    assert quota_res["groups"] == []
    assert asyncio.run(pc.get_accounts_summary()) == []
    asyncio.run(pc.aclose())

    # 2. Live quota surfaced by GetUserQuotaSummary
    class QuotaProxy(FakeProxyClient):
        async def get_quota_summary(self) -> dict[str, Any]:
            return {"available": True, "source": "/v1/quota", "groups": [{"name": "default", "remaining": 0.9}]}

    app_q = create_app(
        db_path=":memory:",
        proxy_client=QuotaProxy(),  # type: ignore[arg-type]
        use_official_ui=False,
        csrf_token="ws-secret",
        require_auth_bootstrap=True,
    )
    client_q = TestClient(app_q)
    q_resp = client_q.post(
        f"{SERVICE_PREFIX}/GetUserQuotaSummary",
        json={},
        headers={"x-codeium-csrf-token": "ws-secret"},
    )
    assert q_resp.status_code == 200
    assert q_resp.json()["available"] is True
    assert q_resp.json()["groups"][0]["name"] == "default"

    # 3. WS auth enforcement: 4403 on bad/missing token, OK with ?token=
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client_q.websocket_connect("/connect-websocket?token=wrong"):
            pass
    assert exc_info.value.code == 4403

    with client_q.websocket_connect("/connect-websocket?token=ws-secret") as ws:
        ws.send_json({
            "streamId": "auth_ws",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/GetStatus",
            "stream": False,
            "payload": {},
        })
        frame = ws.receive_json()
        assert frame["type"] == "data" and frame["payload"]["binaryRequired"] is False
        assert ws.receive_json()["statusCode"] == 200

    # 4. Real approval gate resolved by HandleCascadeUserInteraction
    async def _run_approval() -> bool:
        waiter = asyncio.create_task(app_q.state.request_approval("apr-1", "cid-apr"))
        await asyncio.sleep(0.02)
        res = client_q.post(
            f"{SERVICE_PREFIX}/HandleCascadeUserInteraction",
            json={"cascadeId": "cid-apr", "approvalId": "apr-1", "approved": True},
            headers={"x-codeium-csrf-token": "ws-secret"},
        )
        assert res.status_code == 200 and res.json()["resolved"] is True
        return await waiter

    assert asyncio.run(_run_approval()) is True

    # 5. launch_electron_ls.sh --stamp wrapper check
    launcher = Path(__file__).resolve().parent / "launch_electron_ls.sh"
    out = subprocess.run([str(launcher), "--stamp"], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0
    assert "Built at CL: 0" in out.stdout


def test_mcp_integration_and_file_snapshot_revert(tmp_path: Path) -> None:
    import json

    mcp_cfg = tmp_path / "mcp_config.json"
    mcp_cfg.write_text(
        json.dumps({"mcpServers": {"demo": {"command": "echo", "args": [], "disabled": True}}}),
        encoding="utf-8",
    )
    fake = FakeProxyClient()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        mcp_config_path=mcp_cfg,
        require_auth_bootstrap=False,
    )
    client = TestClient(app)

    # MCP RPCs
    states = client.post(f"{SERVICE_PREFIX}/RefreshMcpServers", json={}).json()["states"]
    assert len(states) == 1 and states[0]["name"] == "demo" and states[0]["status"] == "disabled"
    assert len(client.post(f"{SERVICE_PREFIX}/GetMcpServerStates", json={}).json()["states"]) == 1
    assert client.post(f"{SERVICE_PREFIX}/ListMcpPrompts", json={}).json()["prompts"] == []
    assert client.post(f"{SERVICE_PREFIX}/ListMcpResources", json={}).json()["resources"] == []

    # Fast search (substring & code search)
    target_file = tmp_path / "hello_search.py"
    target_file.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
    sf = client.post(f"{SERVICE_PREFIX}/SearchFiles", json={"query": "hello_search"}).json()
    assert "hello_search.py" in sf["files"]
    sc = client.post(f"{SERVICE_PREFIX}/SearchCode", json={"query": "beta = 2"}).json()
    assert sc["totalResults"] == 1
    assert sc["results"][0]["line"] == 2

    # Real FileSnapshotStore capture -> preview diff -> revert via RPCs
    cid = client.post(f"{SERVICE_PREFIX}/StartCascade", json={}).json()["cascadeId"]
    w1 = client.post(
        f"{SERVICE_PREFIX}/WriteFile",
        json={"cascadeId": cid, "path": "hello_search.py", "content": "alpha = 99\n"},
    )
    assert w1.status_code == 200
    assert target_file.read_text(encoding="utf-8") == "alpha = 99\n"

    preview = client.post(f"{SERVICE_PREFIX}/GetRevertPreview", json={"cascadeId": cid, "stepIndex": -1}).json()
    assert len(preview["fileChanges"]) == 1
    assert preview["fileChanges"][0]["action"] == "restore"
    assert "-alpha = 99" in preview["fileChanges"][0]["diff"]

    reverted = client.post(f"{SERVICE_PREFIX}/RevertToCascadeStep", json={"cascadeId": cid, "stepIndex": -1}).json()
    assert str(target_file.resolve()) in reverted["fileRevert"]["revertedFiles"]
    assert target_file.read_text(encoding="utf-8") == "alpha = 1\nbeta = 2\n"

    # WatchDirectory change event (sleep briefly so initial baseline scan completes first)
    import time

    with client.websocket_connect("/connect-websocket") as ws:
        ws.send_json({
            "streamId": "wd1",
            "type": "start",
            "procedure": f"{SERVICE_PREFIX}/WatchDirectory",
            "stream": True,
            "payload": {"path": str(tmp_path), "intervalSec": 0.3},
        })
        time.sleep(0.2)
        (tmp_path / "new_watch_file.txt").write_text("hi", encoding="utf-8")
        ev = ws.receive_json()
        assert ev["type"] == "data"
        assert ev["payload"]["changed"] is True
        assert any("new_watch_file.txt" in p for p in ev["payload"]["added"])
        ws.send_json({"streamId": "wd1", "type": "cancel"})


def test_system_prompt_control_modes_and_persistence(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("RULE_MARKER_123", encoding="utf-8")
    db_file = tmp_path / "sp_test.sqlite3"
    sp_override_file = tmp_path / "custom_sp.txt"
    sp_override_file.write_text("FROM_FILE_OVERRIDE", encoding="utf-8")

    class CapturingToolProxy(FakeProxyClient):
        async def chat_completion_with_tools(
            self,
            *,
            model: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            tool_choice: str = "auto",
            temperature: float | None = None,
        ) -> dict[str, Any]:
            self.calls.append({"model": model, "messages": messages})
            return {"content": "ok", "thinking": "", "tool_calls": []}

    fake = CapturingToolProxy()
    app = create_app(
        db_path=db_file,
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    client = TestClient(app)

    # default mode
    d0 = client.get("/v1/lite/system-prompt").json()
    assert d0["mode"] == "default"
    assert "Environment:" in d0["effectivePreview"]
    assert "RULE_MARKER_123" in d0["effectivePreview"]

    # invalid mode rejected
    bad = client.post("/v1/lite/system-prompt", json={"mode": "bogus"})
    assert bad.status_code == 400

    # append mode
    ap = client.post(
        "/v1/lite/system-prompt",
        json={"mode": "append", "text": "APPEND_EXTRA", "includeWorkspaceRules": True},
    ).json()
    assert "Environment:" in ap["effectivePreview"]
    assert "RULE_MARKER_123" in ap["effectivePreview"]
    assert "APPEND_EXTRA" in ap["effectivePreview"]

    # replace mode without rules
    rp = client.post(
        "/v1/lite/system-prompt",
        json={"mode": "replace", "text": "ONLY_CUSTOM", "includeWorkspaceRules": False},
    ).json()
    assert rp["effectivePreview"] == "ONLY_CUSTOM"

    # empty mode omits system message completely in LLM request
    em = client.post(
        "/v1/lite/system-prompt",
        json={"mode": "empty", "text": "IGNORED", "includeWorkspaceRules": False},
    ).json()
    assert em["effectivePreview"] == ""
    client.post(f"{SERVICE_PREFIX}/SendUserCascadeMessage", json={"text": "hello", "sync": True})
    assert all(m.get("role") != "system" for m in fake.calls[-1]["messages"])

    # Persistence across app reload
    app2 = create_app(
        db_path=db_file,
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    c2 = TestClient(app2)
    assert c2.get("/v1/lite/system-prompt").json()["mode"] == "empty"

    # --system-prompt-file seeds mode=replace
    app3 = create_app(
        db_path=db_file,
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        system_prompt_file=sp_override_file,
        require_auth_bootstrap=False,
    )
    c3 = TestClient(app3)
    seeded = c3.get("/v1/lite/system-prompt").json()
    assert seeded["mode"] == "replace"
    assert seeded["text"] == "FROM_FILE_OVERRIDE"
    assert "FROM_FILE_OVERRIDE" in seeded["effectivePreview"]

    # /lite HTML exposes System Prompt Control UI


def test_code_index_mcp_apps_and_transcribe_audio(tmp_path: Path) -> None:
    (tmp_path / "alpha.py").write_text("def unique_fts_marker():\n    return 42\n", encoding="utf-8")
    (tmp_path / "beta.md").write_text("# Docs\nAnother sample line.\n", encoding="utf-8")

    fake = FakeProxyClient()
    app = create_app(
        db_path=":memory:",
        proxy_client=fake,  # type: ignore[arg-type]
        use_official_ui=False,
        workspace_dir=tmp_path,
        require_auth_bootstrap=False,
    )
    client = TestClient(app)

    # FTS5 code index status & rebuild
    idx = client.post("/v1/lite/index/rebuild")
    assert idx.status_code == 200
    data = idx.json()
    assert data["ftsAvailable"] is True
    assert data["indexedFiles"] == 2
    hits = app.state.code_index.search("unique_fts_marker") if hasattr(app.state, "code_index") else None
    assert hits is None or any(h["path"] == "alpha.py" for h in hits)
    st = client.post(f"{SERVICE_PREFIX}/GetIndexStatus", json={}).json()
    assert st["indexedFiles"] == 2

    # MCP Apps hooks
    launch = client.post(f"{SERVICE_PREFIX}/LaunchMcpApp", json={"serverName": "demo", "uri": "app://demo"}).json()
    assert launch["ok"] is True
    assert launch["serverName"] == "demo"
    res = client.post(f"{SERVICE_PREFIX}/GetMcpAppResource", json={"serverName": "missing", "uri": "app://x"}).json()
    assert "error" in res
    call = client.post(f"{SERVICE_PREFIX}/CallMcpAppTool", json={"serverName": "missing", "tool": "ping"}).json()
    assert call.get("isError") is True

    # Audio transcription graceful error when empty
    tr = client.post(f"{SERVICE_PREFIX}/TranscribeAudio", json={}).json()
    assert tr["ok"] is False
    assert "No audio" in tr["error"]


def test_agy_history_reader_and_import(tmp_path: Path) -> None:
    import json
    import sqlite3
    from lite_ls.agy_history import AntigravityHistoryReader
    from lite_ls.store import TrajectoryStore

    # Build a synthetic read-only Antigravity data dir.
    db_path = tmp_path / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT
        )
        """
    )
    cid = "11111111-2222-3333-4444-555555555555"
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
        (cid, "Sample Imported Chat", "Hello preview", 2, "2026-12-21T10:00:00Z", "[]"),
    )
    conn.commit()
    conn.close()

    log_dir = tmp_path / "brain" / cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    transcript = log_dir / "transcript.jsonl"
    transcript.write_text(
        "\n".join([
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nHello from AGY\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>",
                "created_at": "2026-12-21T10:00:00Z",
            }),
            json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": "Hi there! Imported cleanly.",
                "model": "gemini-helium-medium",
                "created_at": "2026-12-21T10:00:05Z",
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    reader = AntigravityHistoryReader(data_dir=tmp_path)
    items = reader.list_conversations()
    assert len(items) == 1
    assert items[0]["conversationId"] == cid
    assert items[0]["hasTranscript"] is True

    msgs = reader.read_messages(cid)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user" and msgs[0]["content"] == "Hello from AGY"
    assert msgs[1]["role"] == "assistant" and "Imported cleanly" in msgs[1]["content"]

    store = TrajectoryStore(":memory:")
    res = reader.import_into_store(cid, store)
    assert res["ok"] is True
    assert res["title"] == "Sample Imported Chat"
    assert res["importedMessages"] == 2
    steps = store.get_steps(res["cascadeId"])
    assert len(steps) == 2
    assert steps[0]["content"] == "Hello from AGY"
    assert steps[1]["content"] == "Hi there! Imported cleanly."
