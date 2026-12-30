import os
import socket
from pathlib import Path
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from agy_proxy.cli import build_parser
from agy_proxy.server import create_app
from agy_proxy.web_launcher import (
    DEFAULT_GOOGLE_API_URL,
    DEFAULT_GOOGLE_CC_ENDPOINT,
    build_web_args,
    find_language_server,
    get_csrf_token,
    get_web_status,
    is_port_in_use,
    kill_electron_instances,
)


def test_find_language_server_explicit_file(tmp_path):
    mock_bin = tmp_path / "language_server"
    mock_bin.write_text("#!/bin/sh\nexit 0\n")
    mock_bin.chmod(0o755)

    # persist=False prevents overwriting the real ~/.config/agy-proxy/config.json
    found = find_language_server(custom_path=mock_bin, persist=False)
    assert found == mock_bin.resolve()


def test_find_language_server_explicit_dir(tmp_path):
    mock_bin = tmp_path / "language_server"
    mock_bin.write_text("#!/bin/sh\nexit 0\n")
    mock_bin.chmod(0o755)

    # persist=False prevents overwriting the real ~/.config/agy-proxy/config.json
    found = find_language_server(custom_path=tmp_path, persist=False)
    assert found == mock_bin.resolve()


def test_find_language_server_env_var(tmp_path, monkeypatch):
    mock_bin = tmp_path / "language_server_linux_x64"
    mock_bin.write_text("#!/bin/sh\nexit 0\n")
    mock_bin.chmod(0o755)

    monkeypatch.setenv("ANTIGRAVITY_LS_PATH", str(mock_bin))
    found = find_language_server()
    assert found == mock_bin.resolve()


def test_get_csrf_token(monkeypatch):
    # When CSRF_TOKEN is in env
    monkeypatch.setenv("CSRF_TOKEN", "custom-secret-token-12345")
    assert get_csrf_token() == "custom-secret-token-12345"

    # When CSRF_TOKEN is unset
    monkeypatch.delenv("CSRF_TOKEN", raising=False)
    token = get_csrf_token()
    assert isinstance(token, str)
    assert len(token) >= 8


def test_is_port_in_use():
    # Bind a temporary socket to guarantee it's in use
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert is_port_in_use(port) is True

    # Once closed, verify it's free
    assert is_port_in_use(port) is False


def test_build_web_args_with_proxy(tmp_path):
    fake_bin = tmp_path / "language_server"
    args = build_web_args(
        ls_path=fake_bin,
        port=44741,
        csrf_token="my-token",
        proxy_url="http://127.0.0.1:8000",
        ide_version="2.25.0",
    )
    assert str(fake_bin) in args
    assert "--standalone" in args
    assert "--override_ide_name" in args
    assert "antigravity" in args
    assert "--subclient_type" in args
    assert "hub" in args
    assert "--override_ide_version" in args
    assert "2.25.0" in args
    assert "--http_server_port" in args
    assert "44741" in args
    assert "--https_server_port" in args
    assert args[args.index("--https_server_port") + 1] == "0"
    assert "--csrf_token" in args
    assert "my-token" in args
    assert "--enable_sidecars" in args
    assert "--disable_telemetry=true" in args
    assert "--persistent_mode=true" in args
    assert "--api_server_url" in args
    assert "http://127.0.0.1:8000" in args
    assert "--cloud_code_endpoint" in args


def test_build_web_args_without_proxy(tmp_path):
    fake_bin = tmp_path / "language_server"
    args = build_web_args(
        ls_path=fake_bin,
        port=44741,
        csrf_token="my-token",
        proxy_url=None,
    )
    assert "--standalone" in args
    assert "--api_server_url" in args
    assert DEFAULT_GOOGLE_API_URL in args
    assert "--cloud_code_endpoint" in args
    assert DEFAULT_GOOGLE_CC_ENDPOINT in args


def test_build_web_args_direct_mode(tmp_path):
    fake_bin = tmp_path / "language_server"
    args = build_web_args(
        ls_path=fake_bin,
        port=44741,
        csrf_token="my-token",
        proxy_url="http://127.0.0.1:8000",
        direct=True,
    )
    assert "--standalone" in args
    assert "--api_server_url" in args
    assert DEFAULT_GOOGLE_API_URL in args
    assert "http://127.0.0.1:8000" not in args
    assert "--cloud_code_endpoint" in args
    assert DEFAULT_GOOGLE_CC_ENDPOINT in args


def test_get_web_status_mock():
    with patch("agy_proxy.web_launcher.is_port_in_use", return_value=True), \
         patch("agy_proxy.web_launcher.get_running_instances", return_value={
             "electron_running": False,
             "electron_pids": [],
             "language_server_running": True,
             "language_server_pids": [99999],
             "language_server_details": [{"pid": 99999, "standalone": True}],
         }):
        status = get_web_status(port=44741)
        assert status["status"] == "running"
        assert status["scheme"] == "http"
        assert status["url"] == "http://127.0.0.1:44741/"
        assert status["pid"] == 99999
        assert status["electron_running"] is False
        assert status["estimated_ram_saved_mb"] == 1600


def test_build_web_args_https_opt_in(tmp_path):
    fake_bin = tmp_path / "language_server"
    args = build_web_args(
        ls_path=fake_bin,
        port=44741,
        csrf_token="my-token",
        use_https=True,
    )
    assert "--https_server_port" in args
    assert args[args.index("--https_server_port") + 1] == "44741"
    assert "--http_server_port" not in args


def test_get_web_status_detects_running_https_scheme():
    with patch("agy_proxy.web_launcher.is_port_in_use", return_value=True), \
         patch("agy_proxy.web_launcher.get_running_instances", return_value={
             "electron_running": False,
             "electron_pids": [],
             "language_server_running": True,
             "language_server_pids": [88888],
             "language_server_details": [{"pid": 88888, "standalone": True, "web_port": 44741, "web_scheme": "https"}],
         }):
        status = get_web_status(port=44741)
        assert status["scheme"] == "https"
        assert status["url"] == "https://127.0.0.1:44741/"


def test_kill_electron_instances():
    mock_proc = MagicMock()
    mock_proc.is_running.return_value = False

    with patch("agy_proxy.web_launcher.get_running_instances", return_value={
        "electron_pids": [12345],
    }), patch("psutil.Process", return_value=mock_proc):
        killed = kill_electron_instances()
        assert killed == [12345]
        mock_proc.terminate.assert_called_once()


def test_cli_parser_web_subcommand():
    parser = build_parser()

    # Test 'web' subcommand
    args = parser.parse_args(["web", "--port", "44800", "--kill-electron", "--no-open"])
    assert args.subcommand == "web"
    assert args.port == 44800
    assert args.kill_electron is True
    assert args.no_open is True

    # Test alias 'antigravity-web'
    args_alias = parser.parse_args(["antigravity-web", "--status"])
    assert args_alias.subcommand == "antigravity-web"
    assert args_alias.status is True

    # Test alias 'web-mode'
    args_mode = parser.parse_args(["web-mode", "--browser", "helium", "-v"])
    assert args_mode.subcommand == "web-mode"
    assert args_mode.browser == "helium"
    assert args_mode.verbose is True

    # Test --debug sets verbose
    args_dbg = parser.parse_args(["web", "--debug"])
    assert args_dbg.subcommand == "web"
    assert args_dbg.verbose is True

    # Test --open sets open
    args_open = parser.parse_args(["web", "--open"])
    assert args_open.open is True

    # Test default open is False and verbose is False
    args_default = parser.parse_args(["web"])
    assert args_default.verbose is False
    assert args_default.open is False
    assert args_default.direct is False

    # Test --direct and --no-proxy
    args_direct = parser.parse_args(["web", "--direct"])
    assert args_direct.direct is True

    args_no_proxy = parser.parse_args(["web", "--no-proxy"])
    assert args_no_proxy.direct is True


def test_server_api_web_status():
    app = create_app()
    client = TestClient(app)

    with patch("agy_proxy.web_launcher.get_web_status", return_value={
        "status": "running",
        "port": 44741,
        "url": "https://127.0.0.1:44741/",
        "pid": 11872,
        "electron_running": False,
        "estimated_ram_saved_mb": 1600,
    }):
        resp = client.get("/api/web/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "running"
        assert data["url"] == "https://127.0.0.1:44741/"
        assert data["pid"] == 11872
        assert data["estimated_ram_saved_mb"] == 1600


def test_server_api_web_launch():
    app = create_app()
    client = TestClient(app)

    with patch("agy_proxy.web_launcher.launch_antigravity_web", return_value=0):
        resp = client.post("/api/web/launch", json={"port": 44741, "no_open": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["url"] == "http://127.0.0.1:44741/"

        resp_https = client.post("/api/web/launch", json={"port": 44741, "no_open": True, "use_https": True})
        assert resp_https.status_code == 200
        assert resp_https.json()["url"] == "https://127.0.0.1:44741/"


def test_build_web_args_with_bundle(tmp_path):
    fake_bin = tmp_path / "language_server"
    bundle_dir = tmp_path / "web_ui"
    args = build_web_args(
        ls_path=fake_bin,
        port=44741,
        csrf_token="my-token",
        web_bundle_path=bundle_dir,
    )
    assert "--web_bundle_path" in args
    assert str(bundle_dir) in args


def test_extract_and_patch_web_bundle(tmp_path):
    import io
    import zipfile
    from agy_proxy.web_launcher import (
        is_bundle_patched,
        prepare_patched_web_bundle,
    )

    # 1. Create a dummy zip archive containing main.js and index.html
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as z:
        dummy_js = (
            'restrictToCorpDomain:!0; '
            'var tk=a=>a.modelOrAlias?{label:a.label,value:a.modelOrAlias.choice.case==="model"?a.modelOrAlias.choice.value:I.Model.UNSPECIFIED,modelAlias:a.modelOrAlias.choice.case==="alias"?a.modelOrAlias.choice.value:void 0; '
            'function gMa({children:a,userStatus:b}){return .Provider,{value:g},a)}'
        )
        z.writestr("main.js", dummy_js)
        z.writestr("index.html", '<html><head><title>Test</title></head><body></body></html>')

    zip_bytes = zip_buffer.getvalue()

    # 2. Embed this zip inside a dummy binary
    fake_bin = tmp_path / "language_server"
    fake_bin.write_bytes(b"\x7fELF_PREFIX_HEADER" + zip_bytes)
    os.chmod(fake_bin, 0o755)

    out_bundle = tmp_path / "extracted_bundle"
    assert not is_bundle_patched(out_bundle)

    # 3. Test prepare_patched_web_bundle
    res_dir = prepare_patched_web_bundle(fake_bin, bundle_dir=out_bundle, force=True)
    assert res_dir == out_bundle
    assert is_bundle_patched(out_bundle)

    # Check patched main.js content
    main_js_content = (out_bundle / "main.js").read_text()
    assert "MODEL_ENUM_MAP" in main_js_content
    assert "_sep_ordered_v16" in main_js_content
    assert "cleanTemplate" in main_js_content
    assert "gemini-3.1-flash-image" in main_js_content
    assert "tab_flash_lite_preview" in main_js_content
    assert "chat_20706" not in main_js_content
    assert "gemini-3-pro-image" not in main_js_content
    assert "gemini-2.5-flash-image" not in main_js_content
    assert "image/jpeg" in main_js_content
    assert "── Fast Completion (Unlimited) ───" in main_js_content
    assert "agy.selectedModelLabel" in main_js_content

    # Check patched index.html content
    index_html_content = (out_bundle / "index.html").read_text()
    assert "Auto-unlock Developer" in index_html_content
    assert "enable-jetbox-terminal-v2" in index_html_content


def test_cli_web_patched_flags():
    parser = build_parser()
    args_p = parser.parse_args(["web", "--patched", "-f", "-d", "/tmp/custom_bundle"])
    assert args_p.subcommand == "web"
    assert args_p.patched is True
    assert args_p.force_patch is True
    assert args_p.bundle_dir == "/tmp/custom_bundle"

    args_p_short = parser.parse_args(["web", "-P"])
    assert args_p_short.patched is True


def test_patch_web_bundle_dynamic_structural(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle_dir = tmp_path / "dynamic_bundle"
    bundle_dir.mkdir()

    # JS with completely arbitrary minified identifiers
    dummy_js = (
        'restrictToCorpDomain:!0; '
        'var myConv=p=>p.modelOrAlias?{label:p.label,value:p.modelOrAlias.choice.case==="model"?p.modelOrAlias.choice.value:EnumNs.Model.UNSPECIFIED,modelAlias:p.modelOrAlias.choice.case==="alias"?p.modelOrAlias.choice.value:void 0; '
        'return ReactLib.createElement(ArbitraryItemComp,{"data-testid":"model-selector-item",value:123}); '
        'function customStateProv({children:a,userStatus:b,lastSelectedAgentModel:c,setLastSelectedAgentModel:e,supportsCustomModels:f,lastModelDefaultOverrideVersionId:g,setLastModelDefaultOverrideVersionId:h,customModelsState:k}){'
        'var [l,m]=(0,ReactLib.useState)(null),u=(0,ReactLib.useMemo)(()=>customHelper(k),[k]);'
        'return ReactLib.createElement(CustomContext.Provider,{value:g},a)}'
    )
    (bundle_dir / "main.js").write_text(dummy_js, encoding="utf-8")
    (bundle_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle_dir) is True

    patched_js = (bundle_dir / "main.js").read_text(encoding="utf-8")
    # Verify dynamic converter patched
    assert "MODEL_ENUM_MAP[p.modelId||p.label]" in patched_js
    # Verify dynamic item renderer patched
    assert "ArbitraryItemComp" in patched_js
    assert "cleanTitle" in patched_js
    # Verify dynamic state provider patched
    assert "function customStateProv({" in patched_js
    assert "CustomContext.Provider" in patched_js
    assert "__enhanceUserStatus(b)" in patched_js
    assert "MODEL_ENUM_MAP" in patched_js


def test_patch_web_bundle_redux_toolkit(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle, is_bundle_patched

    bundle_dir = tmp_path / "redux_bundle"
    bundle_dir.mkdir()

    dummy_js = (
        "'use strict'; "
        "restrictToCorpDomain:!0; "
        'var myConv=p=>p.modelOrAlias?{label:p.label,value:p.modelOrAlias.choice.case==="model"?p.modelOrAlias.choice.value:EnumNs.Model.UNSPECIFIED,modelAlias:p.modelOrAlias.choice.case==="alias"?p.modelOrAlias.choice.value:void 0; '
        'return ReactLib.createElement(ArbitraryItemComp,{"data-testid":"model-selector-item",value:123}); '
        'const SCa=vk({name:"userStatus",initialState:()=>q(I.UserStatusSchema),reducers:{setUserStatus:(a,b)=>b.payload}}); '
        'const ICa=a=>a.userStatus?.cascadeModelConfigData; '
        'function Ls({visibleModelConfigs:a,customModels:b,modelSorts:c},e){if(a.length!==0||b.length!==0){var f=e?.model;if(f===I.Model.GOOGLE_GEMINI_INTERNAL_BYOM){if(a=(e?.customLabel?b.find(g=>g.label===e.customLabel):void 0)??b.at(0))return a}else if(f!==void 0&&(a=Sk(f,a)))return a;return c.at(0)?.groups.at(0)?.options.at(0)??b.at(0)}} '
        'var T=R.isCustom?R:xac(p,k,R.label);if(T){ '
    )
    (bundle_dir / "main.js").write_text(dummy_js, encoding="utf-8")
    (bundle_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle_dir) is True

    patched_js = (bundle_dir / "main.js").read_text(encoding="utf-8")
    assert "MODEL_ENUM_MAP" in patched_js
    assert "__enhanceUserStatus(b.payload)" in patched_js
    assert "__enhanceUserStatus(a.userStatus)?.cascadeModelConfigData" in patched_js
    assert 'localStorage.getItem("agy.selectedModelLabel")' in patched_js
    assert 'localStorage.setItem("agy.selectedModelLabel",R.label)' in patched_js
    assert is_bundle_patched(bundle_dir) is True


def test_patch_web_bundle_modern_uq_and_custom_label(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle, is_bundle_patched

    bundle_dir = tmp_path / "modern_redux_bundle"
    bundle_dir.mkdir()

    dummy_js = (
        "'use strict'; "
        "restrictToCorpDomain:!0; "
        'var myConv=p=>p.modelOrAlias?{label:p.label,value:p.modelOrAlias.choice.case==="model"?p.modelOrAlias.choice.value:EnumNs.Model.UNSPECIFIED,modelAlias:p.modelOrAlias.choice.case==="alias"?p.modelOrAlias.choice.value:void 0; '
        'return ReactLib.createElement(ArbitraryItemComp,{"data-testid":"model-selector-item",value:123}); '
        'const SCa=vk({name:"userStatus",initialState:()=>q(I.UserStatusSchema),reducers:{setUserStatus:(a,b)=>b.payload}}); '
        'const ICa=a=>a.userStatus?.cascadeModelConfigData; '
        'function Uq({visibleModelConfigs:a,customModels:b,modelSorts:c},d){if(a.length!==0||b.length!==0){var f=d?.model;if(f!==void 0&&f!==E.Model.UNSPECIFIED){let g=d?.customLabel?b.find(h=>h.value===f&&h.label===d.customLabel):void 0;if(g)return g;if((a=Npa(f,a))||(a=b.find(h=>h.value===f)))return a}return c.at(0)?.groups.at(0)?.options.at(0)??b.at(0)}} '
        'var W=U.isCustom?U:kMc(t,m,U.label);if(W){l(vGa({conversationId:b,model:W.value,customLabel:W.isCustom?W.label:void 0,contextWindow:Y}))} '
    )
    (bundle_dir / "main.js").write_text(dummy_js, encoding="utf-8")
    (bundle_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle_dir) is True

    patched_js = (bundle_dir / "main.js").read_text(encoding="utf-8")
    assert "MODEL_ENUM_MAP" in patched_js
    assert "_getDynEnum" in patched_js
    assert "_sep_ordered_v18" in patched_js
    assert "customLabel:W.label" in patched_js
    assert 'localStorage.getItem("agy.selectedModelLabel")' in patched_js
    assert is_bundle_patched(bundle_dir) is True


def test_patch_web_bundle_graceful_degradation(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle_dir = tmp_path / "unrecognized_bundle"
    bundle_dir.mkdir()

    # JS with no recognizable state provider at all
    dummy_js = (
        'restrictToCorpDomain:!0; '
        'console.log("Unrecognized bundle with different layout");'
    )
    (bundle_dir / "main.js").write_text(dummy_js, encoding="utf-8")
    (bundle_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    # Should succeed without throwing exception
    assert patch_web_bundle(bundle_dir) is True

    patched_js = (bundle_dir / "main.js").read_text(encoding="utf-8")
    assert "restrictToCorpDomain:!1" in patched_js
    assert (bundle_dir / ".patched").is_file()


def test_sync_bundle_proxy_mode_direct_vs_proxy(tmp_path):
    from agy_proxy.web_launcher import (
        prepare_patched_web_bundle,
        sync_bundle_proxy_mode,
    )
    import io
    import zipfile

    # 1. Create a dummy binary with zip
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as z:
        dummy_js = 'restrictToCorpDomain:!0; var tk=a=>a.modelOrAlias?{label:a.label,value:1}; function gMa({children:a,userStatus:b}){return .Provider,{value:g},a)}'
        z.writestr("main.js", dummy_js)
        z.writestr("index.html", '<html><head><title>Test</title></head><body></body></html>')
    zip_bytes = zip_buffer.getvalue()

    fake_bin = tmp_path / "language_server"
    fake_bin.write_bytes(b"\x7fELF_PREFIX_HEADER" + zip_bytes)
    os.chmod(fake_bin, 0o755)

    out_bundle = tmp_path / "bundle_mode_test"

    # Test 1: prepare in direct mode (proxy_active=False)
    prepare_patched_web_bundle(fake_bin, bundle_dir=out_bundle, force=True, direct=True)
    html_direct = (out_bundle / "index.html").read_text()
    assert "window.__AGY_PROXY_ACTIVE__ = false;" in html_direct

    # Test 2: sync to proxy mode without re-extracting
    sync_bundle_proxy_mode(out_bundle, proxy_active=True)
    html_proxy = (out_bundle / "index.html").read_text()
    assert "window.__AGY_PROXY_ACTIVE__ = true;" in html_proxy

    # Test 3: prepare again with proxy_active=True and direct=False
    prepare_patched_web_bundle(fake_bin, bundle_dir=out_bundle, force=False, direct=False, proxy_active=True)
    html_proxy2 = (out_bundle / "index.html").read_text()
    assert "window.__AGY_PROXY_ACTIVE__ = true;" in html_proxy2

    # Check main.js has image models and conditional webModels
    js_content = (out_bundle / "main.js").read_text()
    assert "gemini-3.1-flash-image" in js_content
    assert "isProxyActive" in js_content


def test_enhance_user_status_direct_and_proxy_models(tmp_path):
    import json
    import subprocess
    import shutil
    from agy_proxy.web_launcher import patch_web_bundle

    bundle_dir = tmp_path / "model_test_bundle"
    bundle_dir.mkdir()
    dummy_js = 'restrictToCorpDomain:!0; var tk=a=>a.modelOrAlias?{label:a.label,value:1}; function gMa({children:a,userStatus:b}){return .Provider,{value:g},a)}'
    (bundle_dir / "main.js").write_text(dummy_js, encoding="utf-8")
    (bundle_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle_dir) is True
    patched_js = (bundle_dir / "main.js").read_text(encoding="utf-8")

    # Verify all expected model IDs and enums are present in MODEL_ENUM_MAP
    assert '"gemini-4-argon":1417' in patched_js
    assert '"gemini-4-argon-high":1417' in patched_js
    assert '"gemini-4-argon-medium":1418' in patched_js
    assert '"gemini-4-argon-low":1419' in patched_js
    assert '"gemini-4-neon":1533' in patched_js
    assert '"gemini-4-neon-high":1532' in patched_js
    assert '"gemini-pro-orchestrator-neon":1537' in patched_js
    assert '"claude-sonnet-5-5-high":1405' in patched_js
    assert '"claude-opus-5-5-high":1402' in patched_js
    assert '"gemini-3.8-flash-deepagent":1522' in patched_js
    assert '"gemini-3.7-flash":1315' in patched_js
    assert '"gemini-3.6-flash-high":1524' in patched_js
    assert '"gemini-3.1-pro-high":1531' in patched_js

    # If node is installed, execute the patched enhanceUserStatus in both direct and proxy modes
    node_bin = shutil.which("node")
    if node_bin:
        start = patched_js.find("var MODEL_ENUM_MAP={")
        end = patched_js.find("};", patched_js.find("return b}}", start)) + 2
        enhancer_js = patched_js[start:end]

        test_script = f"""
        {enhancer_js}
        
        function runTest(isProxy) {{
            global.window = {{ __AGY_PROXY_ACTIVE__: isProxy }};
            var initialUserStatus = {{
                cascadeModelConfigData: {{
                    clientModelConfigs: [
                        {{ label: "Gemini 3.8 Flash (High)", disabled: false }},
                        {{ label: "Gemini 4 Argon", modelId: "gemini-4-argon-disabled", disabled: true }}
                    ],
                    clientModelSorts: [
                        {{ name: "Recommended", groups: [{{ modelLabels: ["Gemini 3.8 Flash (High)", "Gemini 4 Argon"] }}] }}
                    ]
                }}
            }};
            var enhanced = __enhanceUserStatus(initialUserStatus);
            var recGroup = enhanced.cascadeModelConfigData.clientModelSorts[0].groups[0];
            var configs = enhanced.cascadeModelConfigData.clientModelConfigs;
            return {{
                labels: recGroup.modelLabels,
                configs: configs.map(c => ({{ label: c.label, disabled: c.disabled, value: c.value }}))
            }};
        }}
        
        var directRes = runTest(false);
        var proxyRes = runTest(true);
        console.log(JSON.stringify({{ direct: directRes, proxy: proxyRes }}));
        """
        proc = subprocess.run([node_bin, "-e", test_script], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        
        # In direct mode (offline / without proxy):
        direct_labels = out["direct"]["labels"]
        assert "── Default ──────────────────" in direct_labels
        assert "── Web ──────────────────" not in direct_labels
        assert "── Antigravity ───────────" in direct_labels
        assert "── Fast Completion (Unlimited) ───" in direct_labels
        assert "── Image Generation ─────────" in direct_labels
        
        # Verify key v2.37.0 models are in direct mode and removed models are stripped
        assert "Gemini 4 Neon (Medium)" in direct_labels
        assert "Gemini 4 Hydrogen (High)" in direct_labels
        assert "Gemini 4 Hydrogen (XHigh)" in direct_labels
        assert "Orchestrator (Neon)" in direct_labels
        assert "Gemini 4 Argon (High)" not in direct_labels
        assert "Gemini 3.8 Flash (High)" not in direct_labels
        assert "Claude Sonnet 4.6 (Thinking)" not in direct_labels
        assert "Claude Opus 4.6 (Thinking)" not in direct_labels
        assert "GPT-OSS 120B (Medium)" not in direct_labels
        assert "Gemini Pro Agent" not in direct_labels
        assert "Gemini 2.5 Pro" not in direct_labels
        assert "Claude Sonnet 5.5 (High)" in direct_labels
        assert "Claude Opus 5.5 (High)" in direct_labels
        assert "Gemini 3.8 Flash (Tiered)" in direct_labels
        assert "Gemini 3.8 Flash (DeepAgent)" not in direct_labels
        assert "Gemini Riftrunner" not in direct_labels
        assert "Orchestrator (Argon)" in direct_labels
        assert "Claude 4.5 Haiku" not in direct_labels
        assert "Gemini Flash (Execution Worker)" not in direct_labels
        assert "Gemini 3.1 Flash (Image)" in direct_labels
        assert "Tab Flash Lite Preview [Unlimited]" in direct_labels
        
        # Verify no Web models leaked into direct mode
        for lbl in direct_labels:
            assert "(Web)" not in lbl
            
        # Verify all standard models have disabled: false (in v2.34.0+ Gemini 4 Carbon is fully active)
        for cfg in out["direct"]["configs"]:
            if not cfg["label"].startswith("──"):
                assert cfg["disabled"] is False, f"Model {cfg['label']} should be enabled"
        carbon_cfg = next((c for c in out["direct"]["configs"] if "Gemini 4 Carbon" in c["label"]), None)
        assert carbon_cfg is not None
        assert carbon_cfg["disabled"] is False
                
        # In proxy mode:
        proxy_labels = out["proxy"]["labels"]
        assert "── Web ──────────────────" in proxy_labels
        assert "Gemini 4 Hydrogen (Web) (High)" in proxy_labels
        assert "Gemini 3.1 Pro (Web) (High)" in proxy_labels
        assert "Gemini 4 Argon (High)" not in proxy_labels
        assert "Claude Sonnet 5.5 (High)" in proxy_labels


def test_can_open_browser_cooldown(tmp_path, monkeypatch):
    from agy_proxy.web_launcher import can_open_browser

    lock_file = tmp_path / ".config" / "agy-proxy" / ".browser_open_ts"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # First call should succeed and record timestamp
    assert can_open_browser(cooldown=5.0) is True
    assert lock_file.exists()

    # Immediate second call should be throttled
    assert can_open_browser(cooldown=5.0) is False

    # Simulate timestamp from 10 seconds ago
    import time
    old_time = time.time() - 10.0
    (tmp_path / ".config" / "agy-proxy" / ".browser_open_ts").write_text(str(old_time))

    # Now it should succeed again
    assert can_open_browser(cooldown=5.0) is True


def test_launch_antigravity_web_default_no_open(tmp_path):
    from agy_proxy.web_launcher import launch_antigravity_web

    mock_bin = tmp_path / "language_server"
    mock_bin.write_text("#!/bin/sh\nexit 0\n")
    mock_bin.chmod(0o755)

    with patch("agy_proxy.web_launcher.find_language_server", return_value=mock_bin), \
         patch("agy_proxy.web_launcher.get_running_instances", return_value={"electron_running": False, "language_server_running": True}), \
         patch("agy_proxy.web_launcher.is_port_in_use", return_value=True), \
         patch("agy_proxy.web_launcher.open_browser_async") as mock_open:

        # Default launch with open_browser=False
        res = launch_antigravity_web(open_browser=False, ls_path=mock_bin)
        assert res == 0
        mock_open.assert_not_called()

        # Explicit launch with open_browser=True
        res = launch_antigravity_web(open_browser=True, ls_path=mock_bin)
        assert res == 0
        mock_open.assert_called_once()


def test_detect_platform_key():
    from agy_proxy.web_launcher import detect_platform_key, DOWNLOAD_URLS
    key = detect_platform_key()
    # Must return a string or None
    assert key is None or isinstance(key, str)
    # On this test system (Linux x64), should return linux-x64
    import platform as _platform
    system = _platform.system().lower()
    machine = _platform.machine().lower()
    if system == "linux" and machine in ("x86_64", "amd64"):
        assert key == "linux-x64"
    elif system == "linux" and machine in ("aarch64", "arm64"):
        assert key == "linux-arm"
    # Verify all known keys have valid URL entries
    for pkey, (url, atype) in DOWNLOAD_URLS.items():
        assert url.startswith("https://")
        assert atype in ("tar.gz", "dmg", "exe")


def test_download_language_server_tar(tmp_path):
    """Simulates downloading and extracting a tar.gz archive with a fake language_server."""
    import io
    import tarfile as _tarfile
    from unittest.mock import patch
    from agy_proxy.web_launcher import download_language_server

    # Create a fake tar.gz in memory
    buf = io.BytesIO()
    with _tarfile.open(fileobj=buf, mode="w:gz") as tar:
        content = b"#!/bin/sh\necho language_server\n"
        info = _tarfile.TarInfo(name="Antigravity/resources/bin/language_server")
        info.size = len(content)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(content))
    tar_bytes = buf.getvalue()

    def fake_download(url, dest: Path):
        dest.write_bytes(tar_bytes)

    with patch("agy_proxy.web_launcher._download_with_progress", side_effect=fake_download):
        result = download_language_server(
            dest_dir=tmp_path / "bin",
            interactive=False,
            platform_key="linux-x64",
        )

    assert result is not None
    assert result.is_file()
    assert result.name == "language_server"
    assert os.access(result, os.X_OK)


def test_download_language_server_dmg_and_exe(tmp_path):
    """Verifies that DMG and EXE extractors are defined and handle missing 7z / invalid archives gracefully."""
    from agy_proxy.web_launcher import (
        _extract_language_server_from_dmg,
        _extract_language_server_from_exe,
    )

    dummy_file = tmp_path / "dummy.dmg"
    dummy_file.write_bytes(b"not a valid archive")

    # Graceful degradation on invalid archive
    res_dmg = _extract_language_server_from_dmg(dummy_file, tmp_path / "out_dmg")
    assert res_dmg is None

    res_exe = _extract_language_server_from_exe(dummy_file, tmp_path / "out_exe")
    assert res_exe is None


def test_cli_download_server_flag(tmp_path):
    """agy-proxy web --download-server flag should be parsed without error."""
    from agy_proxy.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["web", "--download-server"])
    assert args.download_server is True


def test_patch_web_bundle_ws_liveness_if_else_and_dial_timeouts(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    sample_js = (
        'function $bc(a,b){if(!NP(a,b)){var c=a.inboundFrameSeq;'
        'a.probeTimer=setTimeout(()=>{if(!NP(a,b))if(a.inboundFrameSeq!==c)bcc(a,b)?ccc(a,b):OP(a);'
        'else{var d=bcc(a,b);OP(a);b.close();acc(a,b,"liveness probe timed out");'
        'd&&a.options.recordError?.(bh.WEBSOCKET_LIVENESS_PROBE_FAILED,Error("no frames for 7000ms and ping unanswered; closing socket"))}},\n'
        '5E3)}}function dcc(a,b){return!1}'
        'function ccc(a,b){a.probeTimer=setTimeout(()=>{NP(a,b)||(bcc(a,b)?a.inboundFrameSeq!==c?ccc(a,b):$bc(a,b):OP(a))},2E3)}'
        'var h=(a?this.options.initialDialTimeoutMs:void 0)??this.options.dialTimeoutMs;'
        'f=new lcc({url:"ws://127.0.0.1/connect-websocket",dialTimeoutMs:4E3,initialDialTimeoutMs:7E3});'
    )
    (bundle / "main.js").write_text(sample_js, encoding="utf-8")
    assert patch_web_bundle(bundle) is True
    patched = (bundle / "main.js").read_text(encoding="utf-8")
    assert "liveness probe timed out" not in patched
    assert "},9E4)" in patched
    assert "},3E4)}" in patched
    assert "dialTimeoutMs:3E4,initialDialTimeoutMs:3E4" in patched


def test_dynamic_aistudio_models_replace_hardcoded_list(tmp_path):
    import json
    import shutil
    import subprocess
    from agy_proxy.web_launcher import patch_web_bundle

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    sample_js = (
        "function gMa({children:a,userStatus:b,lastSelectedAgentModel:c,setLastSelectedAgentModel:e,"
        "supportsCustomModels:f,lastModelDefaultOverrideVersionId:g,setLastModelDefaultOverrideVersionId:h,"
        "customModelsState:k}){return A.createElement(fMa.Provider,{value:g},a)}"
    )
    (bundle / "main.js").write_text(sample_js, encoding="utf-8")
    assert patch_web_bundle(bundle) is True
    patched_js = (bundle / "main.js").read_text(encoding="utf-8")

    start = patched_js.find("var MODEL_ENUM_MAP={")
    end = patched_js.find("};", patched_js.find("return b}}", start)) + 2
    enhancer_js = patched_js[start:end]

    script = f"""
    {enhancer_js}
    global.window = {{
      __AGY_PROXY_ACTIVE__: true,
      __AGY_AISTUDIO_MODELS__: [
        {{ label: "Gemma 4 31B IT (API)", alias: "aistudio/gemma-4-31b-it", base_model_id: null, thinking_effort: null }},
        {{ label: "Gemini 4 Helium (AI Studio)", alias: "aistudio/gemini-4-helium", base_model_id: null, thinking_effort: null }},
        {{ label: "Gemini 4 Helium — Thinking Low (AI Studio)", alias: "aistudio/gemini-4-helium-low", base_model_id: "aistudio/gemini-4-helium", thinking_effort: "low" }},
        {{ label: "Gemini 4 Helium — Thinking High (AI Studio)", alias: "aistudio/gemini-4-helium-high", base_model_id: "aistudio/gemini-4-helium", thinking_effort: "high" }},
        {{ label: "Gemini 3 Flash Preview (API) (Low)", alias: "aistudio/gemini-3-flash-preview-low", base_model_id: "aistudio/gemini-3-flash-preview", thinking_effort: "low" }},
        {{ label: "Gemini 3 Flash Preview (API) (High)", alias: "aistudio/gemini-3-flash-preview-high", base_model_id: "aistudio/gemini-3-flash-preview", thinking_effort: "high" }}
      ]
    }};
    var res = __enhanceUserStatus({{
      cascadeModelConfigData: {{
        clientModelConfigs: [],
        clientModelSorts: [{{ name: "Recommended", groups: [{{ modelLabels: [] }}] }}]
      }}
    }});
    console.log(JSON.stringify({{
      ids: res.cascadeModelConfigData.clientModelConfigs.map(c => c.modelId),
      labels: res.cascadeModelConfigData.clientModelSorts[0].groups[0].modelLabels,
      groupedKeys: Object.keys(res.cascadeModelConfigData.groupedModels || {{}}),
      heliumName: (res.cascadeModelConfigData.groupedModels["aistudio/gemini-4-helium"] || {{}}).displayName || "",
      heliumLevels: (res.cascadeModelConfigData.groupedModels["aistudio/gemini-4-helium"] || {{}}).supportedThinkingLevels || []
    }}));
    """
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout)

    for want in [
        "aistudio/gemma-4-31b-it",
        "aistudio/gemini-4-helium-low",
        "aistudio/gemini-4-helium-high",
        "aistudio/gemini-3-flash-preview-low",
        "aistudio/gemini-3-flash-preview-high",
    ]:
        assert want in out["ids"], f"missing {want} in {out['ids']}"

    assert "aistudio/gemini-4-helium" not in out["ids"]
    assert "aistudio/gemini-4-neon-high" not in out["ids"]
    assert "aistudio/gemini-3.1-pro-preview-high" not in out["ids"]
    assert out["heliumName"] == "Gemini 4 Helium (AI Studio)"
    assert "Thinking" not in out["heliumName"]
    assert "Gemma 4 31B IT (API)" in out["labels"]
    assert "aistudio/gemini-4-helium" in out["groupedKeys"]
    assert "aistudio/gemini-3-flash-preview" in out["groupedKeys"]
    assert "aistudio/gemma-4-31b-it" not in out["groupedKeys"]
    assert [l["thinkingSuffix"] for l in out["heliumLevels"]] == ["low", "high"]


def test_fetch_latest_hub_release_and_build_tag():
    import json
    from agy_proxy.web_launcher import (
        fetch_latest_hub_release,
        get_hub_build_tag,
        get_download_urls,
        _BUILD_TAG,
    )

    # 1. Test fallback when updater is unreachable or mock returns error
    with patch("urllib.request.urlopen", side_effect=Exception("network unreachable")):
        rel = fetch_latest_hub_release()
        assert rel is None
        tag = get_hub_build_tag(fetch_dynamic=True)
        assert tag == _BUILD_TAG

    # 2. Test successful dynamic release query
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps([
        {"version": "2.26.0", "execution_id": "6546645232517120"}
    ]).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("urllib.request.urlopen", return_value=mock_resp):
        rel = fetch_latest_hub_release()
        assert rel is not None
        assert rel["version"] == "2.26.0"
        assert rel["execution_id"] == "6546645232517120"
        tag = get_hub_build_tag(fetch_dynamic=True)
        assert tag == "2.26.0-6546645232517120"

    # 3. Test get_download_urls
    urls = get_download_urls("2.26.0-12345")
    assert "linux-x64" in urls
    assert "2.26.0-12345" in urls["linux-x64"][0]


def test_patch_web_bundle_plugin_scheme(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    (bundle / "main.js").write_text("console.log('test');", encoding="utf-8")
    (bundle / "index.html").write_text("<html><head><title>Web Hub</title></head><body></body></html>", encoding="utf-8")

    success = patch_web_bundle(bundle)
    assert success is True

    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    assert "Plugin scheme compatibility for Web Hub" in patched_html
    assert "plugin://" in patched_html
    assert "/plugin/" in patched_html


def test_patch_web_bundle_deepagent_flags(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    (bundle / "main.js").write_text("console.log('test');", encoding="utf-8")
    (bundle / "index.html").write_text("<html><head><title>Web Hub</title></head><body></body></html>", encoding="utf-8")

    success = patch_web_bundle(bundle)
    assert success is True

    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    assert '"enable-deepagent": true' in patched_html
    assert '"enable-subagent-hub": true' in patched_html
    assert '"enable-swarm": true' in patched_html


def test_patch_web_bundle_quota_and_auth_safeguards(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    js_content = (
        "const dummy=1;\n"
        "var IVb=(a,b,c,d,f)=>(f=BZ(a,b,c,d,f))?{code:'MODEL_QUOTA_LIMIT_EXCEEDED'}:{code:void 0};\n"
        'else h!=="signedOut"&&h!=="validatingLogin"&&SD(a,!1)\n'
        'function OMc(a){console.error(`[ProtoRegistry] Unknown type: ${a}. Demoting to Empty message to prevent crash.`);return Jba}\n'
        'catch(f){c(),console.warn("Failed to send developer Mendel flag overrides to the language server",f)}\n'
        'this.completionPromise||(this.completionPromise=(new Promise((c,d)=>{this.doResolve=c;this.doReject=d})).then(\n'
        'function Q9(){if(P9)return P9;a=AHd?.();if(!a)throw Error("Missing LS CSRF token cookie");return a}\n'
        'function kLd(){return document.cookie.split("; ").find(a=>a.startsWith("csrfToken="))?.split("=")[1]}\n'
        'if(x.aborted)break;console.warn(`[Summaries] ${f} stream error:`,C)}\n'
        'setEnterpriseSummariesEnabled:u=>{u!==d.getState()&&d.setState(u)}\n'
        'getPermissionSettings:async()=>f(u=>\nu.getPermissionSettings(ec(ska,{})))\n'
        'onError:c=>{console.warn("[ProjectUpdates] Enterprise stream error:",c)}\n'
        'try{let I=new URL(B),J=new URL(D,"http://dummy.local");I.pathname=J.pathname;\n'
        'allow="microphone; fullscreen; bluetooth; autoplay;"\n'
    )
    (bundle / "main.js").write_text(js_content, encoding="utf-8")
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    success = patch_web_bundle(bundle)
    assert success is True

    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    assert "var IVb=()=>({code:void 0});" in patched_js
    assert "guarded from forced signout" in patched_js
    assert "function OMc(a){return Jba}" in patched_js
    assert "catch(f){c(),a.appliedKey=d}" in patched_js
    assert "name===\\\"Canceled\\\"" in patched_js or 'name==="Canceled"' in patched_js
    assert "Missing LS CSRF token cookie" not in patched_js
    assert "antigravity-web-session" in patched_js
    assert "window.__APP_CONFIG__?.csrfToken" in patched_js
    assert 'f==="Enterprise"' in patched_js
    assert "d.setState(!1)" in patched_js
    assert "getPermissionSettings:async()=>f(u=>u.getPermissionSettings(ec(ska,{})).catch(()=>({globalPreset:3})))" in patched_js
    assert "I.hostname=window.location.hostname" in patched_js
    assert 'allow="microphone; fullscreen; autoplay;"' in patched_js

    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    assert "agy_session_csrf_token" in patched_html
    assert "csrfToken=" in patched_html
    assert '"enable-enterprise-remote-ai": false' in patched_html
    assert '"enable-remote-ai": false' in patched_html


def test_patch_web_bundle_v237_enterprise_and_flag_persistence(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle, is_bundle_patched

    bundle = tmp_path / "v237_bundle"
    bundle.mkdir()
    js_content = (
        "restrictToCorpDomain:!0;\n"
        "var MODEL_ENUM_MAP={};\n"
        "// _sep_ordered_v28 tab_flash_lite_preview gemini-3.1-flash-image agy.selectedModelLabel\n"
        "if(x.aborted)break;console.warn(`[Summaries] ${f} stream error:`,B)}\n"
        "setEnterpriseSummariesEnabled:t=>\n{t!==d.getState()&&d.setState(t)}\n"
        "getPermissionSettings:async()=>f(t=>t.getPermissionSettings(kc(Fka,{})))\n"
        "listRemotePlugins:async w=>g(x=>x.listRemotePlugins(vc(Nka,w)))\n"
        'var p=m===Zr(n);d(gh.TRAJECTORY_NOT_FOUND,`Trajectory not found (${p?"displayed":"not displayed"}).`);p&&c();\n'
        "var cfg={enableLatencyTelemetry:!0};\n"
        'var Rbe={feature:T$,applyAll:[{runtimeGating:{...Qbe,customFlag:"enable-remote-ai"},feature:{cloud:!0}},{runtimeGating:{...Qbe,customFlag:"enable-enterprise-remote-ai"},feature:{enterprise:!0}}]};\n'
        'function jNd(a,b){yj({abort:b,createStream:c=>a.lsClient.projectUpdatesStream({backend:3},{signal:c}),onMessage:c=>{c.update.case==="projectList"&&(a.enterpriseProjectIds=c.update.value.projectIds,t7(a))},onError:c=>{console.warn("[ProjectUpdates] Enterprise stream error:",c)},onDisconnect:()=>{console.warn("[ProjectUpdates] Enterprise disconnected")}})}\n'
    )
    (bundle / "main.js").write_text(js_content, encoding="utf-8")
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    (bundle / ".patched").write_text("patched=true\n", encoding="utf-8")

    # Unpatched v2.37.0 Enterprise sites should cause is_bundle_patched to return False
    assert is_bundle_patched(bundle) is False

    assert patch_web_bundle(bundle) is True
    assert is_bundle_patched(bundle) is True

    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    assert 'if(x.aborted||f==="Enterprise")break;console.warn(`[Summaries] ${f} stream error:`,B)}' in patched_js
    assert "setEnterpriseSummariesEnabled:t=>{d.setState(!1)}" in patched_js
    assert "getPermissionSettings:async()=>f(t=>t.getPermissionSettings(kc(Fka,{})).catch(()=>({globalPreset:3})))" in patched_js
    assert 'listRemotePlugins:async w=>g(x=>x.listRemotePlugins(vc(Nka,w)).catch(err=>{if(String(err).includes("cloud conversations")||String(err).includes("failed_precondition"))return{plugins:[]};throw err}))' in patched_js
    assert 'p&&d(gh.TRAJECTORY_NOT_FOUND,`Trajectory not found (${p?"displayed":"not displayed"}).`);' in patched_js
    assert "enableLatencyTelemetry:!1" in patched_js
    assert '{runtimeGating:{...Qbe,customFlag:"enable-enterprise-remote-ai"},feature:{enterprise:!1}}' in patched_js
    assert "function jNd(){/* Enterprise projectUpdatesStream (backend:3) suppressed */}" in patched_js
    assert "projectUpdatesStream({backend:3}" not in patched_js

    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    # Ensure curFlags is not pre-mutated before `var changed = false;`
    changed_idx = patched_html.index("var changed = false;")
    assert 'curFlags["enable-enterprise-remote-ai"] = false' not in patched_html[:changed_idx]
    assert 'curFlags["enable-remote-ai"] = false' not in patched_html[:changed_idx]
    assert 'id="agy-perf-lite"' in patched_html
    assert '"enable-holiday-frost": false' in patched_html
    assert '"markdown-virtualize-long-documents": true' in patched_html


def test_extract_auth_urls_from_log_offset(tmp_path):
    from agy_proxy.web_launcher import extract_auth_urls_from_log

    log_file = tmp_path / "server.log"
    # Write historical log with an old auth URL
    old_content = (
        "Server starting up...\n"
        "ANTIGRAVITY_OPEN_URL: https://accounts.google.com/o/oauth2/auth?state=old_token_1\n"
        "Server running on port 44741\n"
    )
    log_file.write_text(old_content, encoding="utf-8")
    initial_offset = log_file.stat().st_size

    # From initial offset, no new URLs should be found
    urls, next_offset = extract_auth_urls_from_log(log_file, start_offset=initial_offset)
    assert urls == []
    assert next_offset == initial_offset

    # Now append a brand new log line with a new auth URL
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("ANTIGRAVITY_OPEN_URL: https://accounts.google.com/o/oauth2/auth?state=new_token_2\n")

    urls, final_offset = extract_auth_urls_from_log(log_file, start_offset=next_offset)
    assert len(urls) == 1
    assert "state=new_token_2" in urls[0]
    assert final_offset > next_offset


def test_patch_webm_encoder(tmp_path):
    from agy_proxy.web_launcher import patch_webm_encoder

    # Create dummy webm_encoder with Google GRTE interpreter string
    test_bin = tmp_path / "webm_encoder"
    old_interp = b"/usr/grte/v5/lib64/ld-linux-x86-64.so.2\x00"
    content = b"\x7fELF" + b"A" * 100 + old_interp + b"B" * 100
    test_bin.write_bytes(content)

    assert patch_webm_encoder(test_bin) is True
    patched = test_bin.read_bytes()
    assert b"/lib64/ld-linux-x86-64.so.2\x00" in patched
    assert b"/usr/grte/v5" not in patched
    assert len(patched) == len(content)

    # Calling again should return False (already patched)
    assert patch_webm_encoder(test_bin) is False


def test_patch_web_bundle_v2_31_0_mic_and_carbon(tmp_path):
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "v2_31_bundle"
    bundle.mkdir()

    raw_js = (
        'var tk=a=>a.modelOrAlias?{label:a.label,value:1}; '
        'kz({channelCount:1,echoCancellation:!0,noiseSuppression:!0},l); '
        'useMemo)(()=>{var ra=[...(P.data??[]),...(O.data??[]),...(Q.data??[])];C&&c&&F.sideQuestion&&ra.unshift({$typeName:"exa.cortex_pb.WorkflowSpec",name:"btw",description:"Ask a quick question without interrupting the main conversation.",path:"btw",content:""});return ra}, '
        'function gMa({children:a,userStatus:b}){return .Provider,{value:g},a)}'
    )
    (bundle / "main.js").write_text(raw_js, encoding="utf-8")
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle) is True

    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    # Verify carbon model mapping injected
    assert '"gemini-4-carbon":1670' in patched_js
    # Verify mic enhancement injected
    assert 'autoGainControl:!0,googEchoCancellation:!0' in patched_js

    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    assert '"enable-swarm-overview": true' in patched_html
    assert '"enable-citc-workspace-hygiene-rule": false' in patched_html
    assert '"jetski-generative-ui": true' in patched_html


def test_patch_web_bundle_arbitrary_var_and_carbon_base(tmp_path):
    """Verifies that patch_web_bundle handles Carbon in defaultBaseLabels and preserves bundle integrity."""
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "qa_bundle"
    bundle.mkdir()

    raw_js = (
        'kz({channelCount:1,echoCancellation:!0,noiseSuppression:!0},l); '
        'k=(0,B.useMemo)(()=>{var qa=[...(P.data??[]),...(O.data??[]),...(Q.data??[])];D&&c&&F.sideQuestion&&qa.unshift({$typeName:"exa.cortex_pb.WorkflowSpec",name:"btw",description:"Ask a quick question without interrupting the main conversation.",path:"btw",content:""});return qa},[P.data,O.data,Q.data,D,c,F.sideQuestion]); '
        'function gMa({children:a,userStatus:b}){return .Provider,{value:g},a)}'
    )
    (bundle / "main.js").write_text(raw_js, encoding="utf-8")
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    assert patch_web_bundle(bundle) is True

    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    assert 'autoGainControl:!0,googEchoCancellation:!0' in patched_js
    assert '"Gemini 4 Carbon"' in patched_js



def test_real_main_js_syntax_if_present():
    import shutil
    import subprocess
    real_main = Path.home() / ".config" / "agy-proxy" / "web_ui" / "main.js"
    if real_main.exists() and shutil.which("node"):
        res = subprocess.run(["node", "-c", str(real_main)], capture_output=True, text=True)
        assert res.returncode == 0, f"Real main.js has syntax error: {res.stderr}"


def test_find_agy_cli_binary_and_build_hub_args(tmp_path, monkeypatch):
    from agy_proxy.web_launcher import build_hub_args, find_agy_cli_binary

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    monkeypatch.setenv("AGY_CLI_BIN", str(fake_agy))
    found = find_agy_cli_binary()
    assert found == fake_agy.resolve()

    hub_proxy_args = build_hub_args(
        agy_path=found,
        port=44888,
        csrf_token="tok_hub_1",
        proxy_url="http://127.0.0.1:8000/",
        direct=False,
    )
    assert str(found) == hub_proxy_args[0]
    assert "--hub" in hub_proxy_args
    assert "--hub-port=44888" in hub_proxy_args
    assert "--csrf_token=tok_hub_1" in hub_proxy_args
    assert "--cloud_code_endpoint=http://127.0.0.1:8000" in hub_proxy_args
    assert "--api_server_url=http://127.0.0.1:8000" in hub_proxy_args

    hub_direct_args = build_hub_args(
        agy_path=found,
        port=44888,
        csrf_token="tok_hub_2",
        proxy_url="http://127.0.0.1:8000",
        direct=True,
    )
    assert f"--cloud_code_endpoint={DEFAULT_GOOGLE_CC_ENDPOINT}" in hub_direct_args
    assert f"--api_server_url={DEFAULT_GOOGLE_API_URL}" in hub_direct_args


def test_get_running_instances_detects_agy_hub(monkeypatch):
    from agy_proxy.web_launcher import get_running_instances

    fake_proc = MagicMock()
    fake_proc.info = {
        "pid": 999991,
        "name": "agy",
        "cmdline": ["/home/user/.gemini/bin/agy", "--hub", "--hub-port=44741"],
    }

    with patch("agy_proxy.web_launcher.psutil.process_iter", return_value=[fake_proc]):
        res = get_running_instances()

    assert res["language_server_running"] is True
    assert 999991 in res["language_server_pids"]
    details = [d for d in res["language_server_details"] if d["pid"] == 999991]
    assert len(details) == 1
    assert details[0]["hub_mode"] is True
    assert details[0]["standalone"] is True
    assert details[0]["web_port"] == 44741


def test_cli_web_hub_flag_parsing():
    parser = build_parser()
    args = parser.parse_args(["web", "--hub", "--port", "44900"])
    assert args.subcommand == "web"
    assert args.hub is True
    assert args.port == 44900


def test_print_web_banner_full_paths(tmp_path):
    from io import StringIO
    from rich.console import Console
    import agy_proxy.web_launcher as wl

    fake_bin = tmp_path / "bin" / "language_server"
    fake_log = tmp_path / "logs" / "language_server.log"
    fake_bin.parent.mkdir(parents=True)
    fake_log.parent.mkdir(parents=True)
    fake_bin.touch()
    fake_log.touch()

    buf = StringIO()
    test_console = Console(file=buf, width=120)
    orig_console = wl.console
    try:
        wl.console = test_console
        wl.print_web_banner(
            url="https://127.0.0.1:44741/",
            port=44741,
            csrf_token="test-token",
            proxy_url="http://127.0.0.1:8000",
            proxy_active=True,
            ls_path=fake_bin,
            log_path=fake_log,
        )
        output = buf.getvalue()
        assert ".../language_server" not in output
        assert ".../language_server.log" not in output
        assert str(fake_bin.resolve()) in output
        assert str(fake_log.resolve()) in output
    finally:
        wl.console = orig_console


def test_sync_bundle_proxy_mode_idempotent_no_syntax_error(tmp_path):
    """Repeated sync_bundle_proxy_mode calls must never duplicate/corrupt nested try/catch blocks."""
    import re
    import shutil
    import subprocess
    from agy_proxy.web_launcher import patch_web_bundle, sync_bundle_proxy_mode

    bundle = tmp_path / "web_bundle"
    bundle.mkdir()
    (bundle / "main.js").write_text("console.log('test');", encoding="utf-8")
    (bundle / "index.html").write_text(
        "<html><head><title>Web Hub</title></head><body></body></html>",
        encoding="utf-8",
    )

    assert patch_web_bundle(bundle) is True

    # Call sync_bundle_proxy_mode multiple times (including toggling proxy_active)
    sync_bundle_proxy_mode(bundle, proxy_active=True)
    sync_bundle_proxy_mode(bundle, proxy_active=False)
    sync_bundle_proxy_mode(bundle, proxy_active=True)

    html = (bundle / "index.html").read_text(encoding="utf-8")
    assert html.count("/* AGY_PROXY_STATE_START */") == 1
    assert html.count("/* AGY_PROXY_STATE_END */") == 1
    assert html.count('var _cWeb = localStorage.getItem("agy.webModels")') == 1

    # Also verify self-healing of an already-corrupted legacy line with duplicate trailing tail
    corrupted = html.replace(
        "/* AGY_PROXY_STATE_START */ ", ""
    ).replace(
        " /* AGY_PROXY_STATE_END */",
        ' } var _cWeb = localStorage.getItem("agy.webModels"); } catch (e) {}',
    )
    (bundle / "index.html").write_text(corrupted, encoding="utf-8")
    sync_bundle_proxy_mode(bundle, proxy_active=True)

    healed = (bundle / "index.html").read_text(encoding="utf-8")
    assert healed.count("/* AGY_PROXY_STATE_START */") == 1
    assert healed.count('var _cWeb = localStorage.getItem("agy.webModels")') == 1

    if shutil.which("node"):
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", healed)
        for idx, sc in enumerate(scripts):
            if not sc.strip():
                continue
            js_file = tmp_path / f"inline_{idx}.js"
            js_file.write_text(sc, encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            assert proc.returncode == 0, f"Inline script {idx} syntax error: {proc.stderr}"


def test_patch_builtin_sidecars_token_auth(tmp_path):
    """Sidecar index.html should dynamically attach ?token= to scripts, stylesheets, and fetch."""
    from agy_proxy.web_launcher import patch_builtin_sidecars

    sc_dir = tmp_path / "builtin" / "plugins" / "swarm" / "sidecars" / "swarm_board"
    sc_dir.mkdir(parents=True)
    idx = sc_dir / "index.html"
    idx.write_text(
        '<!DOCTYPE html><html><head>'
        '<script src="/preload.js"></script>'
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter">'
        '<link rel="stylesheet" href="/styles.css">'
        '<link rel="stylesheet" href="/hive.css">'
        '</head><body>'
        '<div id="board"></div>'
        '<script src="/gif.js"></script>'
        '<script src="/hive.js"></script>'
        '<script src="/app.js"></script>'
        '</body></html>',
        encoding="utf-8",
    )

    assert patch_builtin_sidecars(tmp_path) == 1
    # Idempotent second call
    assert patch_builtin_sidecars(tmp_path) == 0

    patched = idx.read_text(encoding="utf-8")
    assert "<!-- agy-sidecar-token-auth-v2 -->" in patched
    assert 'window.location.protocol === "about:"' in patched
    assert 'src="/preload.js"' not in patched
    assert 'href="/styles.css"' not in patched
    assert 'https://fonts.googleapis.com/css2?family=Inter' in patched
    assert '["/styles.css", "/hive.css"]' in patched
    assert '["/preload.js", "/gif.js", "/hive.js", "/app.js"]' in patched


def test_find_agy_cli_binary_prefers_gemini_bin_over_local_bin(tmp_path, monkeypatch):
    """Picks the most recently updated agy binary; ties favor ~/.gemini/bin/agy."""
    from agy_proxy.web_launcher import find_agy_cli_binary

    monkeypatch.delenv("AGY_CLI_BIN", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    local_bin = tmp_path / ".local" / "bin" / "agy"
    local_bin.parent.mkdir(parents=True)
    local_bin.write_bytes(b"\x7fELF_old_1_5_11")
    local_bin.chmod(0o755)
    os.utime(local_bin, (1_700_000_000, 1_700_000_000))

    gemini_bin = tmp_path / ".gemini" / "bin" / "agy"
    gemini_bin.parent.mkdir(parents=True)
    gemini_bin.write_bytes(b"\x7fELF_new_1_5_18")
    gemini_bin.chmod(0o755)
    os.utime(gemini_bin, (1_700_000_000, 1_700_000_000))

    # On identical mtime, ~/.gemini/bin/agy wins
    assert find_agy_cli_binary() == gemini_bin.resolve()

    # After `agy update` refreshes ~/.local/bin/agy, the newer binary wins
    os.utime(local_bin, (1_800_000_000, 1_800_000_000))
    assert find_agy_cli_binary() == local_bin.resolve()


def test_download_agy_cli_extracts_and_verifies_sha512(tmp_path, monkeypatch):
    """download_agy_cli fetches manifest, verifies sha512, and extracts agy binary."""
    import hashlib
    import io
    import tarfile
    from agy_proxy.web_launcher import download_agy_cli

    # Create a real in-memory .tar.gz archive containing a fake agy binary
    archive_path = tmp_path / "cli_linux_x64.tar.gz"
    payload = b"\x7fELF_fake_agy_1_5_18_binary"
    with tarfile.open(archive_path, "w:gz") as tf:
        ti = tarfile.TarInfo(name="agy")
        ti.size = len(payload)
        ti.mode = 0o755
        tf.addfile(ti, io.BytesIO(payload))

    archive_bytes = archive_path.read_bytes()
    good_sha512 = hashlib.sha512(archive_bytes).hexdigest()

    def _fake_download(url, dest):
        Path(dest).write_bytes(archive_bytes)

    monkeypatch.setattr("agy_proxy.web_launcher._download_with_progress", _fake_download)

    # 1. Valid checksum -> succeeds and extracts binary
    monkeypatch.setattr(
        "agy_proxy.web_launcher.fetch_latest_cli_release",
        lambda platform_key=None, timeout=5.0: {
            "version": "1.5.18",
            "url": "https://example.invalid/cli_linux_x64.tar.gz",
            "sha512": good_sha512,
        },
    )
    dest_dir = tmp_path / "out_bin"
    installed = download_agy_cli(dest_dir=dest_dir, interactive=False, platform_key="linux-x64")
    assert installed is not None
    assert installed == dest_dir / "agy"
    assert installed.read_bytes() == payload
    assert os.access(installed, os.X_OK)

    # 2. Tampered checksum -> rejected
    monkeypatch.setattr(
        "agy_proxy.web_launcher.fetch_latest_cli_release",
        lambda platform_key=None, timeout=5.0: {
            "version": "1.5.18",
            "url": "https://example.invalid/cli_linux_x64.tar.gz",
            "sha512": "0" * 128,
        },
    )
    bad_dir = tmp_path / "bad_bin"
    assert download_agy_cli(dest_dir=bad_dir, interactive=False, platform_key="linux-x64") is None
    assert not (bad_dir / "agy").exists()


def test_patch_web_bundle_already_exists_recovery(tmp_path):
    """patch_web_bundle patches eLc and SKc to recover from stale draft cascadeId collisions."""
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_ui"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    (bundle / "main.js").write_text(
        'var SKc=()=>{return{cascadeId:u,markStarted:()=>{H=!0;I();Oq(a,L);f({conversationId:u})},'
        'markInitialMessageSent:()=>{H=!0;I();h({conversationId:u})},'
        'rollback:M=>{H=!0;I();c({type:"delete",cascadeId:u})}}};'
        'async function eLc(a,b){var c=e,d=e;try{let f=(a.source??"composer")==="composer";'
        'try{b.startConversation({cascadeId:a.cascadeId})}catch(v){d();let w=n.aborted;'
        'if(w)r.cancelled(),q.rollback();else{r.errored();let x=Jo(v);'
        'b.recordError?.(Qg.CONVERSATION_START_FAILED,v);'
        'let y=f&&b.showRemoteCapacityError?.(void 0,v)!==void 0;q.rollback(y?void 0:x)}}}finally{c()}}',
        encoding="utf-8",
    )

    assert patch_web_bundle(bundle) is True
    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    assert "_agyRetriedDupId" in patched_js
    assert 'String(v).includes("already exists")' in patched_js
    assert 'if(_dr?.kind==="draft")Oq(a,_dr)' in patched_js

    import subprocess
    res = subprocess.run(["node", "--check", str(bundle / "main.js")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_open_browser_async_respects_agy_browser_env(monkeypatch, tmp_path):
    from unittest.mock import patch
    from agy_proxy.web_launcher import open_browser_async

    # 1. AGY_BROWSER=0 disables opening
    monkeypatch.setenv("AGY_BROWSER", "0")
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen, patch("agy_proxy.web_launcher.webbrowser.open") as mock_wb:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        mock_popen.assert_not_called()
        mock_wb.assert_not_called()

    # 2. AGY_BROWSER=/custom/path launches that executable directly
    fake_bin = tmp_path / "custom-browser"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BROWSER", str(fake_bin))

    import time
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        deadline = time.time() + 2.0
        while not mock_popen.called and time.time() < deadline:
            time.sleep(0.02)
        assert mock_popen.called
        assert mock_popen.call_args[0][0][0] == str(fake_bin)


def test_cloud_code_endpoint_regex_detects_space_and_equals():
    import re
    pattern = re.compile(r"--?cloud_code_endpoint(?:=|\s+)(\S+)")
    m_space = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint http://127.0.0.1:8000 --port 44741")
    m_eq = pattern.search("/opt/Antigravity/language_server -cloud_code_endpoint=http://127.0.0.1:8000")
    m_eq2 = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint=http://127.0.0.1:8082")
    assert m_space and m_space.group(1) == "http://127.0.0.1:8000"
    assert m_eq and m_eq.group(1) == "http://127.0.0.1:8000"
    assert m_eq2 and m_eq2.group(1) == "http://127.0.0.1:8082"


def test_launch_web_restarts_on_space_separated_proxy_port_change(tmp_path):
    from agy_proxy.web_launcher import launch_antigravity_web

    fake_ls = tmp_path / "language_server"
    fake_ls.write_bytes(b"fake")
    fake_ls.chmod(0o755)
    mock_instances = {
        "electron_running": False,
        "language_server_running": True,
        "language_server_details": [
            {
                "pid": 1234,
                "standalone": True,
                "web_scheme": "http",
                "cmd": f"{fake_ls} --standalone --cloud_code_endpoint http://127.0.0.1:8000 --http_server_port 44741",
            }
        ],
    }
    with (
        patch("agy_proxy.web_launcher.find_language_server", return_value=fake_ls),
        patch("agy_proxy.web_launcher.get_running_instances", side_effect=[mock_instances, {"electron_running": False, "language_server_running": False, "language_server_details": []}]),
        patch("agy_proxy.web_launcher.discover_running_proxy_url", return_value="http://127.0.0.1:8082"),
        patch("agy_proxy.web_launcher.is_port_in_use", side_effect=[True, False, False]),
        patch("agy_proxy.web_launcher.kill_standalone_instances", return_value=[1234]) as mock_kill,
        patch("agy_proxy.web_launcher.prepare_patched_web_bundle", return_value=tmp_path),
        patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen,
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 5678
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        code = launch_antigravity_web(
            port=44741,
            proxy_url="http://127.0.0.1:8082",
            proxy_port=8082,
            no_open=True,
            detach=True,
            patched=True,
            quiet=True,
        )
        assert code == 0
        mock_kill.assert_called_once_with(port=44741)


def test_patch_web_bundle_disables_magic_workspace(tmp_path):
    """patch_web_bundle disables Google-internal Magic Workspace (CreateMagicProject is unimplemented in external builds)."""
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_ui"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    (bundle / "main.js").write_text(
        'const n4d={openNewConversation:({goToNewConversation:a,turnOnMagicWorkspace:b,projectId:c})=>{a(c);b()},'
        'magicWorkspaceEnabled:!0};'
        'const cfg={projectsCustomizations:{feature:{openNewConversation:({goToNewConversation:B,projectId:C})=>{B(C)},'
        'magicWorkspaceEnabled:!1,sidebarDropdownEntrypoints:W$c,enableGoogleSettingsTab:!1},'
        'applyFirst:[{runtimeGating:{userCohort:["google"],host:[Zi.Extension]},feature:o4d},'
        '{runtimeGating:{userCohort:["google"]},feature:n4d},'
        '{runtimeGating:{host:[Zi.Extension]},\nfeature:{sidebarDropdownEntrypoints:X$c,openNewConversation:M2d}}]}};'
        'const r={setMagicWorkspaceSelected:(a,b)=>{if(a.isMagicWorkspaceSelected=b.payload)a.isPseudoProjectSelected=\n!1,a.lastSelectedProjectId=void 0}};'
        'function restore(k,h,sr,vr){k.get("new-convo-magic-workspace-selected")==="true"?h(sr(!0)):(k=k.get("new-convo-last-selected-project"))&&h(vr(k))}',
        encoding="utf-8",
    )

    assert patch_web_bundle(bundle) is True
    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    patched_html = (bundle / "index.html").read_text(encoding="utf-8")

    assert "magicWorkspaceEnabled:!0" not in patched_js
    assert '{runtimeGating:{userCohort:["google"]},feature:n4d}' not in patched_js
    assert '{runtimeGating:{host:[Zi.Extension]}' in patched_js
    assert "setMagicWorkspaceSelected:(a,b)=>{a.isMagicWorkspaceSelected=!1}" in patched_js
    assert '!1?h(sr(!0)):(k=k.get("new-convo-last-selected-project"))&&h(vr(k))' in patched_js
    assert 'localStorage.removeItem("new-convo-magic-workspace-selected")' in patched_html

    import subprocess
    res = subprocess.run(["node", "--check", str(bundle / "main.js")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_open_browser_async_respects_agy_browser_env(monkeypatch, tmp_path):
    from unittest.mock import patch
    from agy_proxy.web_launcher import open_browser_async

    # 1. AGY_BROWSER=0 disables opening
    monkeypatch.setenv("AGY_BROWSER", "0")
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen, patch("agy_proxy.web_launcher.webbrowser.open") as mock_wb:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        mock_popen.assert_not_called()
        mock_wb.assert_not_called()

    # 2. AGY_BROWSER=/custom/path launches that executable directly
    fake_bin = tmp_path / "custom-browser"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BROWSER", str(fake_bin))

    import time
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        deadline = time.time() + 2.0
        while not mock_popen.called and time.time() < deadline:
            time.sleep(0.02)
        assert mock_popen.called
        assert mock_popen.call_args[0][0][0] == str(fake_bin)


def test_cloud_code_endpoint_regex_detects_space_and_equals():
    import re
    pattern = re.compile(r"--?cloud_code_endpoint(?:=|\s+)(\S+)")
    m_space = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint http://127.0.0.1:8000 --port 44741")
    m_eq = pattern.search("/opt/Antigravity/language_server -cloud_code_endpoint=http://127.0.0.1:8000")
    m_eq2 = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint=http://127.0.0.1:8082")
    assert m_space and m_space.group(1) == "http://127.0.0.1:8000"
    assert m_eq and m_eq.group(1) == "http://127.0.0.1:8000"
    assert m_eq2 and m_eq2.group(1) == "http://127.0.0.1:8082"


def test_launch_web_restarts_on_space_separated_proxy_port_change(tmp_path):
    from agy_proxy.web_launcher import launch_antigravity_web

    fake_ls = tmp_path / "language_server"
    fake_ls.write_bytes(b"fake")
    fake_ls.chmod(0o755)
    mock_instances = {
        "electron_running": False,
        "language_server_running": True,
        "language_server_details": [
            {
                "pid": 1234,
                "standalone": True,
                "web_scheme": "http",
                "cmd": f"{fake_ls} --standalone --cloud_code_endpoint http://127.0.0.1:8000 --http_server_port 44741",
            }
        ],
    }
    with (
        patch("agy_proxy.web_launcher.find_language_server", return_value=fake_ls),
        patch("agy_proxy.web_launcher.get_running_instances", side_effect=[mock_instances, {"electron_running": False, "language_server_running": False, "language_server_details": []}]),
        patch("agy_proxy.web_launcher.discover_running_proxy_url", return_value="http://127.0.0.1:8082"),
        patch("agy_proxy.web_launcher.is_port_in_use", side_effect=[True, False, False]),
        patch("agy_proxy.web_launcher.kill_standalone_instances", return_value=[1234]) as mock_kill,
        patch("agy_proxy.web_launcher.prepare_patched_web_bundle", return_value=tmp_path),
        patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen,
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 5678
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        code = launch_antigravity_web(
            port=44741,
            proxy_url="http://127.0.0.1:8082",
            proxy_port=8082,
            no_open=True,
            detach=True,
            patched=True,
            quiet=True,
        )
        assert code == 0
        mock_kill.assert_called_once_with(port=44741)


def test_resolve_real_language_server_unwraps_patched_wrapper(tmp_path):
    """When language_server is a shell wrapper and language_server.real exists, resolve to .real."""
    from agy_proxy.web_launcher import resolve_real_language_server

    wrapper = tmp_path / "language_server"
    real_bin = tmp_path / "language_server.real"

    wrapper.write_text("#!/usr/bin/env bash\nexec \"${0}.real\" \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    real_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00fake-real-binary-web_bundle_path")
    real_bin.chmod(0o755)

    assert resolve_real_language_server(wrapper) == real_bin
    # Calling directly on real_bin returns it unchanged
    assert resolve_real_language_server(real_bin) == real_bin

    # If .real is missing, return wrapper as-is
    real_bin.unlink()
    assert resolve_real_language_server(wrapper) == wrapper

    # If .real is itself a wrapper script (corrupted backup), do not resolve to it
    real_bin.write_text("#!/bin/bash\necho bad\n", encoding="utf-8")
    assert resolve_real_language_server(wrapper) == wrapper


def test_build_web_args_uses_real_binary_when_patched(tmp_path):
    """build_web_args must target language_server.real instead of the patched wrapper script."""
    from agy_proxy.web_launcher import build_web_args

    wrapper = tmp_path / "language_server"
    real_bin = tmp_path / "language_server.real"
    bundle_dir = tmp_path / "web_ui"
    bundle_dir.mkdir()

    wrapper.write_text("#!/usr/bin/env bash\n# wrapper\n", encoding="utf-8")
    wrapper.chmod(0o755)
    real_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00web_bundle_path")
    real_bin.chmod(0o755)

    args = build_web_args(
        ls_path=wrapper,
        port=44741,
        csrf_token="test-token",
        proxy_url="http://127.0.0.1:8000",
        web_bundle_path=bundle_dir,
    )
    assert args[0] == str(real_bin)
    assert "--web_bundle_path" in args


def test_launch_antigravity_web_invokes_real_binary_not_wrapper(tmp_path):
    """launch_antigravity_web must spawn language_server.real directly and set ANTIGRAVITY_HARNESS_PATH to it."""
    from agy_proxy.web_launcher import launch_antigravity_web

    wrapper = tmp_path / "language_server"
    real_bin = tmp_path / "language_server.real"
    wrapper.write_text("#!/usr/bin/env bash\n# wrapper\n", encoding="utf-8")
    wrapper.chmod(0o755)
    real_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00web_bundle_path")
    real_bin.chmod(0o755)

    mock_proc = MagicMock()
    mock_proc.pid = 42424

    with patch("agy_proxy.web_launcher.find_language_server", return_value=wrapper), \
         patch("agy_proxy.web_launcher.get_running_instances", return_value={"electron_running": False, "language_server_running": False, "language_server_details": []}), \
         patch("agy_proxy.web_launcher.is_port_in_use", return_value=False), \
         patch("agy_proxy.web_launcher.discover_running_proxy_url", return_value="http://127.0.0.1:8000"), \
         patch("agy_proxy.web_launcher.patch_webm_encoder"), \
         patch("agy_proxy.web_launcher.subprocess.Popen", return_value=mock_proc) as mock_popen:

        res = launch_antigravity_web(
            port=44741,
            open_browser=False,
            detach=True,
            patched=False,
            quiet=True,
            log_path=tmp_path / "ls.log",
        )
        assert res == 0
        mock_popen.assert_called_once()
        launched_cmd = mock_popen.call_args[0][0]
        launched_env = mock_popen.call_args[1]["env"]
        assert launched_cmd[0] == str(real_bin)
        assert launched_env["ANTIGRAVITY_HARNESS_PATH"] == str(real_bin)


def test_is_bundle_patched_tracks_real_binary_stat(tmp_path):
    """patch_web_bundle and is_bundle_patched must stat language_server.real, not the wrapper script."""
    from agy_proxy.web_launcher import patch_web_bundle, is_bundle_patched

    wrapper = tmp_path / "language_server"
    real_bin = tmp_path / "language_server.real"
    wrapper.write_text("#!/usr/bin/env bash\n# wrapper v1\n", encoding="utf-8")
    real_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"A" * 1024)

    bundle = tmp_path / "web_ui"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    (bundle / "main.js").write_text("console.log('ok');", encoding="utf-8")

    assert patch_web_bundle(bundle, ls_bin=wrapper) is True
    marker = (bundle / ".patched").read_text(encoding="utf-8")
    assert f"ls_size={real_bin.stat().st_size}" in marker
    assert is_bundle_patched(bundle, ls_bin=wrapper) is True

    # Modifying the wrapper script alone must NOT invalidate the bundle cache
    wrapper.write_text("#!/usr/bin/env bash\n# wrapper v2 with extra comment\n", encoding="utf-8")
    assert is_bundle_patched(bundle, ls_bin=wrapper) is True

    # Updating language_server.real MUST invalidate the bundle cache
    real_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"B" * 2048)
    assert is_bundle_patched(bundle, ls_bin=wrapper) is False


def test_patch_web_bundle_raises_rpc_and_ws_liveness_timeouts(tmp_path):
    """patch_web_bundle raises workflows/rules/skills RPC timeouts (15s->60s) and keeps localhost WS alive when idle."""
    from agy_proxy.web_launcher import patch_web_bundle

    bundle = tmp_path / "web_ui"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    (bundle / "main.js").write_text(
        'const api={'
        'getAllWorkflows:async v=>x.getAllWorkflows(Ac(dha,{workspaceUris:v}),{timeoutMs:15E3}),'
        'getAllRules:async v=>x.getAllRules(Ac(eha,{workspaceUris:v}),{timeoutMs:15E3}),'
        'getAllSkills:async(v,x,y)=>z.getAllSkills(Ac(gha,{workspaceUris:v,includeShadowed:x}),{timeoutMs:15E3})'
        '};'
        'function i6b(a,b){a.probeTimer=setTimeout(()=>{if(b){var d=a.inboundFrameSeq;a.probeTimer=setTimeout(()=>{'
        'a.inboundFrameSeq!==d?i6b(a,b):(h6b(a),b.close(),aP(a,b,"liveness probe timed out"),a.options.recordError?.(dh.WEBSOCKET_LIVENESS_PROBE_FAILED,'
        'Error("no frames for 7000ms and ping unanswered; closing socket")))},5E3)}else h6b(a)},2E3)}'
        'const t={dialTimeoutMs:4E3,initialDialTimeoutMs:7E3};'
        'const f={showHeadCustomizationsInMainScreen:!0};',
        encoding="utf-8",
    )

    assert patch_web_bundle(bundle) is True
    patched_js = (bundle / "main.js").read_text(encoding="utf-8")
    assert "{timeoutMs:15E3}" not in patched_js
    assert patched_js.count("{timeoutMs:6E4}") == 3
    assert "liveness probe timed out" not in patched_js
    assert "a.inboundFrameSeq!==d?i6b(a,b):i6b(a,b)},9E4)}else h6b(a)},3E4)}" in patched_js
    assert "dialTimeoutMs:3E4,initialDialTimeoutMs:3E4" in patched_js
    assert "showHeadCustomizationsInMainScreen:!1" in patched_js
    assert "showHeadCustomizationsInMainScreen:!0" not in patched_js
    patched_html = (bundle / "index.html").read_text(encoding="utf-8")
    assert 'addEventListener("unload"' not in patched_html

    import subprocess
    res = subprocess.run(["node", "--check", str(bundle / "main.js")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_open_browser_async_respects_agy_browser_env(monkeypatch, tmp_path):
    from unittest.mock import patch
    from agy_proxy.web_launcher import open_browser_async

    # 1. AGY_BROWSER=0 disables opening
    monkeypatch.setenv("AGY_BROWSER", "0")
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen, patch("agy_proxy.web_launcher.webbrowser.open") as mock_wb:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        mock_popen.assert_not_called()
        mock_wb.assert_not_called()

    # 2. AGY_BROWSER=/custom/path launches that executable directly
    fake_bin = tmp_path / "custom-browser"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BROWSER", str(fake_bin))

    import time
    with patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen:
        open_browser_async("http://127.0.0.1:44741/", delay=0, force=True)
        deadline = time.time() + 2.0
        while not mock_popen.called and time.time() < deadline:
            time.sleep(0.02)
        assert mock_popen.called
        assert mock_popen.call_args[0][0][0] == str(fake_bin)


def test_cloud_code_endpoint_regex_detects_space_and_equals():
    import re
    pattern = re.compile(r"--?cloud_code_endpoint(?:=|\s+)(\S+)")
    m_space = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint http://127.0.0.1:8000 --port 44741")
    m_eq = pattern.search("/opt/Antigravity/language_server -cloud_code_endpoint=http://127.0.0.1:8000")
    m_eq2 = pattern.search("/opt/Antigravity/language_server --cloud_code_endpoint=http://127.0.0.1:8082")
    assert m_space and m_space.group(1) == "http://127.0.0.1:8000"
    assert m_eq and m_eq.group(1) == "http://127.0.0.1:8000"
    assert m_eq2 and m_eq2.group(1) == "http://127.0.0.1:8082"


def test_launch_web_restarts_on_space_separated_proxy_port_change(tmp_path):
    from agy_proxy.web_launcher import launch_antigravity_web

    fake_ls = tmp_path / "language_server"
    fake_ls.write_bytes(b"fake")
    fake_ls.chmod(0o755)
    mock_instances = {
        "electron_running": False,
        "language_server_running": True,
        "language_server_details": [
            {
                "pid": 1234,
                "standalone": True,
                "web_scheme": "http",
                "cmd": f"{fake_ls} --standalone --cloud_code_endpoint http://127.0.0.1:8000 --http_server_port 44741",
            }
        ],
    }
    with (
        patch("agy_proxy.web_launcher.find_language_server", return_value=fake_ls),
        patch("agy_proxy.web_launcher.get_running_instances", side_effect=[mock_instances, {"electron_running": False, "language_server_running": False, "language_server_details": []}]),
        patch("agy_proxy.web_launcher.discover_running_proxy_url", return_value="http://127.0.0.1:8082"),
        patch("agy_proxy.web_launcher.is_port_in_use", side_effect=[True, False, False]),
        patch("agy_proxy.web_launcher.kill_standalone_instances", return_value=[1234]) as mock_kill,
        patch("agy_proxy.web_launcher.prepare_patched_web_bundle", return_value=tmp_path),
        patch("agy_proxy.web_launcher.subprocess.Popen") as mock_popen,
    ):
        mock_proc = MagicMock()
        mock_proc.pid = 5678
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        code = launch_antigravity_web(
            port=44741,
            proxy_url="http://127.0.0.1:8082",
            proxy_port=8082,
            no_open=True,
            detach=True,
            patched=True,
            quiet=True,
        )
        assert code == 0
        mock_kill.assert_called_once_with(port=44741)


def test_web_launcher_fmt_ext_word_boundaries_and_grouping():
    """Ensures _fmtExt keeps JS \\b word boundaries (no ASCII backspace \\x08) and groups external thinking variants."""
    src = Path(__file__).resolve().parent.parent / "agy_proxy" / "web_launcher.py"
    text = src.read_text(encoding="utf-8")
    assert "\x08" not in text
    assert r'replace(/\\bGpt /g,"GPT-")' in text
    assert r'replace(/\\bDeepseek /g,"DeepSeek ")' in text
    assert "_extHasVar=new Set()" in text
    assert "_extGrpMap={}" in text
    assert "_sep_ordered_v35:!0" in text


def test_find_language_server_interactive_selects_without_auto_download(tmp_path, monkeypatch):
    """Interactive mode lists local candidates for explicit selection and never auto-downloads Google binaries."""
    import sys
    from agy_proxy import web_launcher

    cand_a = tmp_path / "a" / "language_server"
    cand_b = tmp_path / "b" / "language_server"
    cand_a.parent.mkdir(parents=True)
    cand_b.parent.mkdir(parents=True)
    cand_a.write_text("#!/bin/sh\n", encoding="utf-8")
    cand_b.write_text("#!/bin/sh\n", encoding="utf-8")

    saved: list[str] = []
    monkeypatch.setattr(web_launcher, "get_configured_ls_path", lambda: None)
    monkeypatch.setattr(web_launcher, "get_configured_editor_path", lambda: None)
    monkeypatch.setattr(web_launcher, "discover_candidate_language_servers", lambda: [cand_a, cand_b])
    monkeypatch.setattr(web_launcher, "set_configured_ls_path", lambda p: saved.append(p))
    monkeypatch.setattr(
        web_launcher,
        "download_language_server",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not auto-download Google binary")),
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "2")

    picked = web_launcher.find_language_server(interactive=True, persist=True)
    assert picked == cand_b
    assert saved == [str(cand_b)]


def test_lite_ls_launcher_download_from_github_release(tmp_path, monkeypatch):
    """download_lite_ls_binary fetches and extracts lite_ls_go from a mocked GitHub Release tar.gz asset."""
    import io
    import json
    import os
    import tarfile
    from agy_proxy import lite_ls_launcher

    monkeypatch.setattr(lite_ls_launcher, "_lite_ls_release_asset_name", lambda: "lite-ls-go-linux-amd64.tar.gz")
    monkeypatch.setattr(lite_ls_launcher, "_lite_ls_binary_name", lambda: "lite_ls_go")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        payload = b"#!/bin/sh\necho ok\n"
        info = tarfile.TarInfo(name="lite_ls_go")
        info.size = len(payload)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(payload))
    tar_bytes = buf.getvalue()

    class _FakeResp:
        def __init__(self, data: bytes):
            self._bio = io.BytesIO(data)

        def read(self, n: int = -1):
            return self._bio.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "api.github.com" in url:
            body = json.dumps({
                "assets": [{
                    "name": "lite-ls-go-linux-amd64.tar.gz",
                    "browser_download_url": "https://example.invalid/lite-ls-go-linux-amd64.tar.gz",
                }]
            }).encode("utf-8")
            return _FakeResp(body)
        return _FakeResp(tar_bytes)

    monkeypatch.setattr(lite_ls_launcher.urllib.request, "urlopen", _fake_urlopen)

    out = lite_ls_launcher.download_lite_ls_binary(dest_dir=tmp_path)
    assert out is not None and out.is_file()
    assert out.name == "lite_ls_go"
    if os.name != "nt":
        assert os.access(out, os.X_OK)
    assert out.read_bytes() == b"#!/bin/sh\necho ok\n"
