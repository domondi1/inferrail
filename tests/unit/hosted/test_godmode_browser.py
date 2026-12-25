"""God Mode passkeys in a real browser: Chromium with a virtual platform authenticator (the
DevTools stand-in for Touch ID), over a real local server. Skipped without Playwright's Chromium;
run it with `pip install playwright && playwright install chromium-headless-shell`."""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("x402")
pytest.importorskip("fido2")
sync_api = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_godmode import SECRET, _historical_ledger, ce, gmod  # noqa: E402


@pytest.fixture
def origin(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://localhost:{port}"
    ledger = _historical_ledger(tmp_path)
    store = ce.EventStore(tmp_path / "commerce_events.sqlite3")
    app = gmod.create_app(store, tmp_path / "web_read.sqlite3", ledger,
                          gmod.GodModeSettings(login_secret=SECRET, origin=url))  # fmt: skip
    outer = Starlette(routes=[Mount("/ops", app=app)])
    config = uvicorn.Config(outer, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield url
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def chromium():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"no Chromium: {str(exc)[:80]}")
        yield browser
        browser.close()


def _touch_id(page):
    cdp = page.context.new_cdp_session(page)
    cdp.send("WebAuthn.enable")
    made = cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
        "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
        "hasUserVerification": True, "isUserVerified": True,
        "automaticPresenceSimulation": True}})  # fmt: skip
    return cdp, made["authenticatorId"]


@pytest.mark.parametrize("viewport", [(1280, 800), (390, 844)], ids=["desktop", "phone"])
def test_enroll_sign_in_step_up_and_sign_out(origin, chromium, tmp_path, capsys, viewport):
    page = chromium.new_page(viewport={"width": viewport[0], "height": viewport[1]})
    page.set_default_timeout(8000)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept("Renamed") if d.type == "prompt" else d.accept())
    cdp, auth_id = _touch_id(page)

    # One-time link -> passkey -> signed in; the code leaves the address bar at once.
    env = {"READ_DATA_DIR": str(tmp_path), "GODMODE_ORIGIN": origin}
    assert gmod.pk.main(["enroll-link"], env) == 0
    link = next(x for x in capsys.readouterr().out.split() if x.startswith("http"))
    page.goto(link)
    page.wait_for_url("**/ops/enroll")
    page.fill("#pk-label", "Test Mac")
    page.click("#pk-enroll")
    page.wait_for_url("**/ops/security")
    assert "Test Mac" in page.inner_text("main")
    page.click("text=Sign out >> nth=0")
    page.wait_for_url("**/ops/login")

    # The daily path: open, one button, dashboard; then a refresh and the login URL need nothing.
    page.goto(f"{origin}/ops/")
    page.click("text=Sign in with passkey")
    page.wait_for_url(f"{origin}/ops/")
    assert "Transactions" in page.inner_text("nav")
    page.reload()
    page.goto(f"{origin}/ops/login")
    assert page.url == f"{origin}/ops/"
    assert page.evaluate("Object.keys(localStorage).length + document.cookie.length") == 0
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # A change after the fresh window prompts again by itself, then goes through.
    page.goto(f"{origin}/ops/security")
    db = gmod.pk.AuthStore(tmp_path / gmod.pk.DB_NAME)
    db._run("UPDATE sessions SET created_at=created_at-?", gmod.FRESH_S + 1)
    page.click("[data-rename]")
    page.wait_for_selector("td:text-is('Renamed')")

    # The same device can't be added twice, and the page says why.
    page.click("#pk-add")
    page.wait_for_selector("text=already has a passkey")

    # A second device, so the old secret may be turned off (its own prompts are covered above).
    other = page.context.browser.new_page()
    _touch_id(other)
    assert gmod.pk.main(["enroll-link"], env) == 0
    other.goto(next(x for x in capsys.readouterr().out.split() if x.startswith("http")))
    other.click("#pk-enroll")
    other.wait_for_url("**/ops/security")
    other.click("text=Sign out >> nth=0")
    other.wait_for_url("**/ops/login")
    other.click("text=Sign in with passkey")
    other.wait_for_url(f"{origin}/ops/")
    other.context.close()
    page.goto(f"{origin}/ops/security")

    # Turning the old secret off removes it from the login page; after sign-out, Back shows nothing.
    page.click("#disable-secret")
    page.wait_for_selector("text=Only passkeys work")
    page.goto(f"{origin}/ops/transactions")
    page.click("text=Sign out >> nth=0")
    page.wait_for_url("**/ops/login")
    assert page.locator("input[name=secret]").count() == 0
    page.go_back()
    page.wait_for_url("**/ops/login")

    # A refused fingerprint keeps the visitor out with a plain message.
    cdp.send("WebAuthn.setUserVerified", {"authenticatorId": auth_id, "isUserVerified": False})
    page.click("text=Sign in with passkey")
    page.wait_for_selector("#pk-message.alert")
    assert page.url.endswith("/ops/login") and not errors
