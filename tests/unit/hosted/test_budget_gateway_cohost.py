"""Cohosting tests: Inferrail Hosted mounted at /hosted inside the trial gateway's process.

These prove:
- the trial (/try/ API) still works through the combined app;
- the mounted x402 credit route is still payment-protected;
- credentials don't cross between the two apps;
- both lifespans run;
- money state stays in Hosted's own data directory;
- the daily sales cap and the trusted client-IP header work.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")
pytest.importorskip("eth_account")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _x402_fake_facilitator import (  # noqa: E402
    FakeFacilitator,
    decode_payment_required,
    sign_payment,
)

COHOST = Path(__file__).resolve().parents[3] / "hosted" / "budget_gateway" / "cohost.py"
PAY_TO = "0x" + "9" * 40
PROVIDER_KEY = "sk-test-provider-key-0123456789abcdef"


def _load_cohost() -> ModuleType:
    spec = importlib.util.spec_from_file_location("budget_gateway_cohost", COHOST)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["budget_gateway_cohost"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def parts(monkeypatch, tmp_path):
    monkeypatch.setenv("COST_GATEWAY_ISSUE_MAX_PER_IP", "1000")
    cohost = _load_cohost()
    trial_mod, hosted_mod = cohost.load_modules()

    def build(**env):
        settings = hosted_mod.Settings.from_env(
            {
                "BG_DATA_DIR": str(tmp_path / "hosted"),
                "BG_MOUNT_PREFIX": "/hosted",
                "BG_PUBLIC_BASE_URL": "http://testserver/hosted",
                "BG_FREE_RUNS_PER_MONTH": "1",
                "BG_X402_PAY_TO": PAY_TO,
                **env,
            }
        )
        app = cohost.create_combined_app(
            tmp_path / "trial",
            settings,
            facilitator=FakeFacilitator(),
            modules=(trial_mod, hosted_mod),
        )
        return app

    return build, trial_mod, hosted_mod, tmp_path


def _mock_openai():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "x",
                "model": body["model"],
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _hosted_key(c):
    r = c.post("/hosted/v1/workspaces")
    assert r.status_code == 201, r.text
    return r.json()["api_key"]


def test_trial_api_still_works_through_the_combined_app(parts):
    build, *_ = parts
    with TestClient(build()) as c:
        assert c.get("/health").json() == {"status": "ok"}
        trial = c.post("/v1/trial")
        assert trial.status_code == 200
        token = trial.json()["api_key"]
        demo = c.post(
            "/v1/demo/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert demo.status_code == 200
        assert c.get("/hosted/health").json() == {"status": "ok"}


def test_mounted_credit_route_is_still_payment_protected(parts):
    build, *_ = parts
    with TestClient(build()) as c:
        key = _hosted_key(c)
        unpaid = c.post("/hosted/v1/credits/x402", headers={"Authorization": f"Bearer {key}"})
        assert unpaid.status_code == 402  # not a handler 400: the x402 gate matched the route
        req = decode_payment_required(unpaid)
        assert req.resource.url == "http://testserver/hosted/v1/credits/x402"
        signed = sign_payment(req)
        paid = c.post(
            "/hosted/v1/credits/x402",
            headers={"Authorization": f"Bearer {key}", "PAYMENT-SIGNATURE": signed.header},
        )
        assert paid.status_code == 200, paid.text
        status = c.get("/hosted/v1/workspace", headers={"Authorization": f"Bearer {key}"}).json()
        assert status["credits_remaining"] == 1000
        assert c.get("/hosted/pricing").json()["credits"]["x402"]["endpoint"] == (
            "POST /hosted/v1/credits/x402"
        )


def test_hosted_governed_call_works_through_the_mount(parts, monkeypatch):
    build, _, hosted_mod, _ = parts
    monkeypatch.setattr(hosted_mod, "openai_client_factory", _mock_openai())
    with TestClient(build()) as c:
        key = _hosted_key(c)
        r = c.post(
            "/hosted/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "X-Provider-Api-Key": PROVIDER_KEY,
                "X-Inferrail-Attribute-Work-Id": "job",
                "X-Inferrail-Budget-Usd": "0.50",
            },
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r.status_code == 200, r.text
        assert (
            c.get("/hosted/v1/work/job", headers={"Authorization": f"Bearer {key}"}).json()["calls"]
            == 1
        )


def test_credentials_do_not_cross_between_the_apps(parts):
    build, *_ = parts
    with TestClient(build()) as c:
        trial_token = c.post("/v1/trial").json()["api_key"]
        hosted_key = _hosted_key(c)
        assert (
            c.get(
                "/hosted/v1/workspace", headers={"Authorization": f"Bearer {trial_token}"}
            ).status_code
            == 401
        )
        assert (
            c.get("/v1/receipts", headers={"Authorization": f"Bearer {hosted_key}"}).status_code
            == 401
        )


def test_money_state_lives_only_in_the_hosted_data_directory(parts):
    build, _, _, tmp_path = parts
    with TestClient(build()) as c:
        _hosted_key(c)
        c.post("/v1/trial")
    trial_files = {p.name for p in (tmp_path / "trial").iterdir()}
    hosted_files = {p.name for p in (tmp_path / "hosted").iterdir()}
    assert "workspaces.sqlite3" in hosted_files
    assert not any("workspaces" in f or f == "instance.lock" for f in trial_files)


def test_both_lifespans_run_including_reconciliation(parts, monkeypatch):
    build, _, hosted_mod, _ = parts
    seen = []
    monkeypatch.setattr(
        hosted_mod,
        "authorization_checker",
        lambda settings: lambda a, n: seen.append((a, n)) or None,
    )
    app = build()
    ledger = app.state.hosted_app.state.ledger
    ws, _ = ledger.create_workspace()
    ledger.record_pending(
        "x402", "p:1", ws, 1000, 100, authorizer="0xa", nonce="0x1", valid_before=2_000_000_000
    )
    with TestClient(app):
        pass  # startup ran: the trial purge loop started, Hosted reconciled once
    assert seen == [("0xa", "0x1")]


def test_daily_sales_cap_bounds_exposure(parts):
    build, *_ = parts
    with TestClient(build(BG_MAX_DAILY_SALES_USD="1")) as c:
        key = _hosted_key(c)

        def buy():
            unpaid = c.post("/hosted/v1/credits/x402", headers={"Authorization": f"Bearer {key}"})
            signed = sign_payment(decode_payment_required(unpaid))
            return c.post(
                "/hosted/v1/credits/x402",
                headers={"Authorization": f"Bearer {key}", "PAYMENT-SIGNATURE": signed.header},
            )

        assert buy().status_code == 200
        assert buy().status_code == 503  # second $1 sale would exceed the $1/day cap
        status = c.get("/hosted/v1/workspace", headers={"Authorization": f"Bearer {key}"}).json()
        assert status["credits_remaining"] == 1000


def test_creation_throttle_uses_the_trusted_client_ip_header(parts):
    build, *_ = parts
    with TestClient(build(BG_CREATIONS_PER_IP_PER_HOUR="1")) as c:
        assert (
            c.post("/hosted/v1/workspaces", headers={"True-Client-IP": "198.51.100.1"}).status_code
            == 201
        )
        assert (
            c.post("/hosted/v1/workspaces", headers={"True-Client-IP": "198.51.100.1"}).status_code
            == 429
        )
        assert (
            c.post("/hosted/v1/workspaces", headers={"True-Client-IP": "198.51.100.2"}).status_code
            == 201
        )


def test_cohost_refuses_a_wrong_mount_prefix(parts, monkeypatch):
    _, _, hosted_mod, _ = parts
    cohost = sys.modules["budget_gateway_cohost"]
    monkeypatch.setenv("BG_MOUNT_PREFIX", "/other")
    with pytest.raises(RuntimeError):
        cohost.settings_from_env(hosted_mod)


def test_shutdown_releases_hosted_writer_lock_for_a_replacement_app(parts):
    build, _, hosted_mod, tmp_path = parts
    with TestClient(build()):
        with pytest.raises(hosted_mod.InstanceLockError):
            build()
    with TestClient(build()) as client:
        assert client.get("/hosted/health").status_code == 200
    assert (tmp_path / "hosted" / "workspaces.sqlite3").is_file()


def test_failed_startup_releases_hosted_writer_lock(parts, monkeypatch):
    from contextlib import asynccontextmanager

    build, *_ = parts
    app = build()

    @asynccontextmanager
    async def failing_startup(_):
        raise RuntimeError("trial startup failed")
        yield

    monkeypatch.setattr(app.state.trial_app.router, "lifespan_context", failing_startup)
    with pytest.raises(RuntimeError, match="trial startup failed"):
        with TestClient(app):
            pass
    with TestClient(build()) as client:
        assert client.get("/hosted/health").status_code == 200


def test_origin_openapi_lists_hosted_operations_for_x402_catalogs(parts):
    # x402scan registers an endpoint only if the origin's /openapi.json lists it, and reads
    # the price from x-payment-info. An agent must be able to go from the listing to a 402.
    build, *_ = parts
    with TestClient(build()) as c:
        doc = c.get("/openapi.json").json()
        assert doc["openapi"].startswith("3.")
        assert doc["info"]["title"] and doc["info"]["version"]
        # Only Hosted's operations: catalogs described the trial's ops with Hosted's text.
        assert all(path.startswith("/hosted/") for path in doc["paths"])
        assert c.post("/v1/trial").status_code == 200  # the trial itself still works

        signup = doc["paths"]["/hosted/v1/workspaces"]["post"]
        assert signup["security"] == []
        assert "x-payment-info" not in signup
        assert c.post("/hosted/v1/workspaces").status_code == 201

        buy = doc["paths"]["/hosted/v1/credits/x402"]["post"]
        assert buy["x-payment-info"] == {
            "price": {"mode": "fixed", "currency": "USD", "amount": "1.00"},
            "protocols": [{"x402": {}}],
        }
        (requirement,) = buy["security"]
        (scheme,) = requirement
        assert doc["components"]["securitySchemes"][scheme]["type"] == "apiKey"
        for op in (signup, buy):
            assert op["summary"] and op["responses"]
        # The catalog probe sends no key and no body; it must still reach the challenge.
        assert c.post("/hosted/v1/credits/x402").status_code == 402
        assert doc["x-agentcash-guidance"]["llmsTxtUrl"] == "http://testserver/hosted/llms.txt"


def test_the_origin_describes_itself_for_catalog_listings(parts):
    # Catalogs (x402scan, AgentCash) read the origin's title, description and icon, and the
    # OpenAPI contact, guidance and servers. The origin root used to be a 404.
    build, *_ = parts
    with TestClient(build()) as c:
        home = c.get("/")
        assert home.status_code == 200 and "text/html" in home.headers["content-type"]
        assert "<title>Inferrail Hosted</title>" in home.text
        assert 'name="description"' in home.text and 'rel="icon"' in home.text
        icon = c.get("/favicon.ico", follow_redirects=False)
        assert icon.status_code == 301 and icon.headers["location"].startswith("https://")
        doc = c.get("/openapi.json").json()
        assert doc["info"]["contact"]["url"].startswith("https://")
        assert "/hosted/v1/workspaces" in doc["info"]["x-guidance"]
        # A server URL with a path would be prefixed onto every listed route by catalogs.
        assert doc["servers"] == [{"url": "http://testserver"}]
        assert c.post("/v1/trial").status_code == 200  # the trial still owns its routes


def test_origin_openapi_omits_the_purchase_when_x402_is_off(parts):
    build, *_ = parts
    with TestClient(build(BG_X402_PAY_TO="")) as c:
        paths = c.get("/openapi.json").json()["paths"]
        assert "/hosted/v1/workspaces" in paths
        assert "/hosted/v1/credits/x402" not in paths


def test_origin_openapi_includes_operations_added_by_a_cohosted_app(parts):
    build, *_ = parts
    app = build()
    app.state.discovery_paths.append(lambda: {"/other/search": {"post": {"summary": "x"}}})
    with TestClient(app) as c:
        paths = c.get("/openapi.json").json()["paths"]
        assert paths["/other/search"] == {"post": {"summary": "x"}}
        assert "/hosted/v1/credits/x402" in paths


def test_an_agent_can_follow_the_401_instruction_on_the_shared_origin(parts):
    # The mounted app used to say "POST /v1/workspaces", which on this origin is the trial
    # app (404). The instruction must name a URL that works when followed literally.
    build, *_ = parts
    with TestClient(build()) as c:
        detail = c.post("/hosted/v1/credits/x402", headers={"x-api-key": "irw_bad"})
        assert detail.status_code == 402  # the challenge comes first; the key is checked after
        refused = c.get("/hosted/v1/workspace", headers={"x-api-key": "irw_bad"})
        assert refused.status_code == 401
        url = refused.json()["detail"].rsplit("POST ", 1)[1]
        assert url == "http://testserver/hosted/v1/workspaces"
        assert c.post(url).status_code == 201


def test_purchase_with_the_listed_api_key_header_settles_and_points_to_the_credits(parts):
    # The origin's /openapi.json lists the credits purchase with an apiKey scheme named
    # x-api-key; AgentCash's `fetch -H "x-api-key: ..."` sends exactly that.
    build, *_ = parts
    with TestClient(build()) as c:
        key = _hosted_key(c)
        doc = c.get("/openapi.json").json()
        assert doc["components"]["securitySchemes"]["WorkspaceKey"]["name"] == "x-api-key"
        unpaid = c.post("/hosted/v1/credits/x402", headers={"x-api-key": key})
        signed = sign_payment(decode_payment_required(unpaid))
        paid = c.post(
            "/hosted/v1/credits/x402",
            headers={"x-api-key": key, "PAYMENT-SIGNATURE": signed.header},
        )
        assert paid.status_code == 200, paid.text
        follow = paid.json()["next"].split("GET ", 1)[1].split(". ", 1)[0]
        assert follow == "http://testserver/hosted/v1/workspace"
        assert c.get(follow, headers={"x-api-key": key}).json()["credits_remaining"] == 1000


def test_every_operation_in_the_origin_document_exists_and_is_complete(parts):
    # An agent that follows a catalog entry literally must reach a real route.
    build, *_ = parts
    with TestClient(build()) as c:
        key = _hosted_key(c)
        doc = c.get("/openapi.json").json()
        assert {"/hosted/v1/chat/completions", "/hosted/v1/messages"} <= set(doc["paths"])
        for path, item in doc["paths"].items():
            for method, op in item.items():
                assert op["summary"] and op["responses"] and "security" in op, (method, path)
                url = path.replace("{work_id}", "wk-docs")
                r = c.request(method.upper(), url, headers={"x-api-key": key}, json={})
                assert r.status_code not in (404, 405), (method, path, r.status_code)


def test_workspace_creation_says_where_to_send_the_first_call(parts):
    build, *_ = parts
    with TestClient(build()) as c:
        created = c.post("/hosted/v1/workspaces").json()
        url = created["next"].split("POST ", 1)[1].split(" ", 1)[0]
        assert url == "http://testserver/hosted/v1/chat/completions"
        r = c.post(url, headers={"x-api-key": created["api_key"]}, json={})
        assert r.status_code not in (404, 405)


def test_unmatched_paths_on_the_shared_origin_log_as_unmatched_with_a_fixed_probe_label(
    parts, caplog
):
    """A 404 at the origin used to log `route: ""` (the catch-all Mount's own path). It is
    `unmatched`, with a fixed label for paths agents commonly try, and never the raw path."""
    import logging

    build, trial_mod, _, _ = parts
    caplog.set_level(logging.INFO, logger="inferrail.cost_gateway")
    with TestClient(build()) as client:
        ids = {}
        for path in ("/mcp", "/.well-known/mcp.json", "/secret-caller-text-123"):
            r = client.get(path)
            assert r.status_code == 404
            ids[path] = r.headers["x-request-id"]
    formatter = trial_mod._JsonLogFormatter()
    lines = {}
    for record in caplog.records:
        if record.name == "inferrail.cost_gateway":
            line = json.loads(formatter.format(record))
            lines[line.get("request_id")] = line
    assert [lines[ids[p]]["route"] for p in ids] == ["unmatched"] * 3
    assert [lines[ids[p]]["probe"] for p in ids] == ["mcp", "mcp-discovery", "other"]
    assert not any("secret-caller-text" in json.dumps(line) for line in lines.values())


def test_operator_memory_needs_the_operator_token(parts):
    build, *_ = parts
    with TestClient(build()) as client:  # no operator token configured: not there at all
        assert client.get("/v1/operator/memory").status_code == 404
    with TestClient(build(BG_OPERATOR_TOKEN="op-token")) as client:
        assert client.get("/v1/operator/memory").status_code == 401
        assert client.get("/v1/operator/memory",
                          headers={"Authorization": "Bearer nope"}).status_code == 401  # fmt: skip
        r = client.get("/v1/operator/memory", headers={"Authorization": "Bearer op-token"})
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {"rss_mb", "peak_rss_mb", "finder_catalog_entries", "uptime_s"}
        if sys.platform == "linux":
            assert 0 < body["rss_mb"] <= body["peak_rss_mb"]


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/statm")
def test_the_peak_is_never_reported_below_the_current_memory(monkeypatch):
    # statm and ru_maxrss round separately, so "now" can read 1 MB above "peak" (a CI flake).
    import resource
    from types import SimpleNamespace

    cohost = _load_cohost()
    monkeypatch.setattr(resource, "getrusage", lambda _who: SimpleNamespace(ru_maxrss=1024))  # 1 MB
    m = cohost.process_memory()
    assert m["rss_mb"] > 1 and m["peak_rss_mb"] == m["rss_mb"]


def test_a_memory_line_is_logged_at_startup(parts, caplog):
    import logging

    build, *_ = parts
    caplog.set_level(logging.INFO, logger="inferrail.cost_gateway")
    with TestClient(build()) as client:
        client.get("/health")
    [record] = [r for r in caplog.records if r.getMessage() == "memory"]
    assert set(record.cg_fields) == {"rss_mb", "peak_rss_mb", "finder_catalog_entries"}


def test_robust_read_is_in_the_origin_description_and_guidance_when_mounted(parts, monkeypatch):
    # Agent clients copy info.description verbatim as the tool description a model reads, and
    # x-guidance says how to call each product: a mounted product missing from both is invisible
    # to an agent choosing among this origin's endpoints.
    build, *_ = parts
    monkeypatch.setenv("ROBUST_PAY_TO", "0x" + "6" * 40)
    monkeypatch.setenv("ROBUST_RETRY_SECRET", "r" * 32)
    monkeypatch.setenv("ROBUST_X402", "1")
    app = build()
    with TestClient(app) as c:
        doc = c.get("/openapi.json").json()
    assert "/robust/v1/read" in doc["paths"]
    assert "Inferrail Robust Read" in doc["info"]["description"]
    assert "Robust Read: POST http://testserver/robust/v1/read" in doc["info"]["x-guidance"]


def test_robust_reads_paid_mcp_tool_runs_on_the_combined_app(parts, monkeypatch):
    # ROBUST_MCP=1 mounts robust_read at /robust/mcp/; the combined app must run its session
    # manager, as it does Web Read's, or every MCP call to it fails.
    build, *_ = parts
    for k, v in {"ROBUST_PAY_TO": "0x" + "6" * 40, "ROBUST_RETRY_SECRET": "r" * 32,
                 "ROBUST_X402": "1", "ROBUST_MCP": "1"}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    app = build()
    headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    with TestClient(app) as c:
        r = c.post("/robust/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 1,
                   "method": "tools/list", "params": {}})  # fmt: skip
        assert r.status_code == 200, r.text
        assert [t["name"] for t in r.json()["result"]["tools"]] == ["robust_read"]
