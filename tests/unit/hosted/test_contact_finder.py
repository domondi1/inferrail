"""Inferrail Contact Finder: the contacts a website publishes, each email checked without probing
a mailbox, sold like every other task. Charged only when contacts are found."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

pytest.importorskip("x402")

ROOT = Path(__file__).resolve().parents[3]
PAY_TO = "0x" + "7" * 40
SECRET = "s3cret-from-the-marketplace-dashboard"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = sys.modules.get("web_read_service") or _load(
    "web_read_service", ROOT / "hosted" / "web_read" / "service.py"
)
contacts = _load("web_read_contacts", ROOT / "hosted" / "web_read" / "contacts.py")
market_rail = _load("web_read_market_rail", ROOT / "hosted" / "web_read" / "market_rail.py")

SITE = {
    "https://acme.com/": '<a href="/about">About</a> <a href="/contact">Contact us</a>',
    "https://acme.com/contact": ('<a href="mailto:sales@acme.com">Email</a> '
                                 '<a href="tel:+14155550100">Call</a> '
                                 '<a href="https://www.linkedin.com/company/acme">in</a> '
                                 'or write to jane@mailinator.com'),
    "https://acme.com/about": "<p>We build things.</p>",
}  # fmt: skip


class Reader:
    def __init__(self, pages=SITE, refuse=None):
        self.pages, self.refuse, self.urls = pages, refuse, []

    async def fetch(self, url):
        self.urls.append(url)
        if self.refuse:
            raise svc.fetch.Refused(self.refuse, "nope")
        if url not in self.pages:
            raise svc.fetch.Refused("not_found", "404")
        return SimpleNamespace(final_url=url, body=self.pages[url].encode(), encoding="utf-8",
                               content_type="text/html")  # fmt: skip


def dns() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("name")
        if name == "acme.com":
            return httpx.Response(200, json={"Status": 0, "Answer": [
                {"name": name, "type": 15, "data": "10 mx.acme.com."}]})  # fmt: skip
        return httpx.Response(200, json={"Status": 3})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def call(tmp_path, reader, body):
    settings = svc.Settings(pay_to=PAY_TO, resource_url="http://testserver/v1/find",
                            data_dir=tmp_path, price_usd="0.005")  # fmt: skip
    task = contacts.contacts_task(svc, b"0" * 32, reader=reader, client=dns())
    c = TestClient(svc.create_app(settings, task=task, market=market_rail.Market(secret=SECRET)))
    return c, c.post("/market/v1/find", json=body, headers={"X-RapidAPI-Proxy-Secret": SECRET})


def test_finds_published_contacts_contact_pages_first_and_bills_once(tmp_path):
    reader = Reader()
    _, r = call(tmp_path, reader, {"url": "acme.com"})
    assert r.status_code == 200, r.text
    row = r.json()
    by = {e["email"]: e for e in row["emails"]}
    sales = by["sales@acme.com"]
    assert sales["same_domain"] and sales["is_role"] and sales["has_mail_server"] is True
    assert sales["source_url"] == "https://acme.com/contact"
    assert by["jane@mailinator.com"]["is_disposable"] is True
    assert row["phones"] and row["socials"]
    assert "https://acme.com/contact" in reader.urls[1:3]  # contact-like pages in the first batch
    assert r.headers["x-rapidapi-billing"] == "results=1"


def test_no_contacts_or_unreadable_is_free(tmp_path):
    _, r = call(tmp_path / "a", Reader(pages={"https://plain.com/": "<p>hi</p>"}),
                {"url": "plain.com"})  # fmt: skip
    assert r.status_code == 404 and r.json()["error"] == "nothing_found"
    assert "x-rapidapi-billing" not in r.headers
    _, r = call(tmp_path / "b", Reader(refuse="blocked_by_robots"), {"url": "b.com"})
    assert r.status_code != 200 and r.json()["charged"] is False
    assert "x-rapidapi-billing" not in r.headers


def test_page_budget_is_respected(tmp_path):
    reader = Reader()
    _, r = call(tmp_path, reader, {"url": "acme.com", "max_pages": 1})
    assert len(reader.urls) == 1 and r.status_code == 404  # home page only: nothing published


def test_paid_route_quotes_the_price(tmp_path):
    c, _ = call(tmp_path, Reader(), {"url": "acme.com"})
    assert c.post("/v1/find", json={"url": "acme.com"}).status_code == 402
    assert "$0.005 per site where contacts are found" in c.get("/llms.txt").text


def test_cohost_mounts_contact_finder_only_when_configured(tmp_path):
    path = ROOT / "hosted" / "budget_gateway" / "cohost.py"
    cohost = _load("budget_gateway_cohost_contacts", path)

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    assert cohost.contact_finder_from_env(Hosted, env={}) is None
    env = {"CONTACTS_PAY_TO": PAY_TO, "CONTACTS_X402": "1", "CONTACTS_RETRY_SECRET": "r" * 32}
    _, settings = cohost.contact_finder_from_env(Hosted, env=env)
    assert settings.price_usd == "0.005"
    assert settings.resource_url == "https://h.test/contacts/v1/find"
    op = cohost._contacts_paths(settings)["/contacts/v1/find"]["post"]
    assert op["x-payment-info"]["price"]["amount"] == "0.005"


def _credit_app(monkeypatch, tmp_path, reader, price="0.005"):
    cohost = _load("budget_gateway_cohost_contact_credits",
                   ROOT / "hosted" / "budget_gateway" / "cohost.py")
    ws = sys.modules.get("workspaces") or _load(
        "workspaces", ROOT / "hosted" / "budget_gateway" / "workspaces.py"
    )
    ledger = ws.WorkspaceLedger(tmp_path / "workspace.sqlite3", free_runs_per_month=1000)
    workspace, key = ledger.create_workspace()
    credits = cohost.HostedCredits(ledger, "https://h.test", units_per_result=2, card=False)
    hosted = SimpleNamespace(public_base_url="https://h.test/hosted",
                             x402_network="eip155:84532", x402_pay_to="0x" + "1" * 40,
                             data_dir=str(tmp_path / "hosted"))
    load = cohost._load

    def injected(name, path):
        if name == "web_read_contacts":
            return SimpleNamespace(contacts_task=lambda mod, secret: contacts.contacts_task(
                mod, secret, reader=reader, client=dns()))
        return load(name, path)

    monkeypatch.setattr(cohost, "_load", injected)
    configured = cohost.contact_finder_from_env(
        hosted, env={"CONTACTS_PAY_TO": PAY_TO, "CONTACTS_X402": "1",
                     "CONTACTS_RETRY_SECRET": "r" * 32, "CONTACTS_PRICE_USD": price},
        credits=credits, market=market_rail.Market(secret=SECRET))
    return configured, ledger, workspace, key


@pytest.mark.parametrize(("price", "units"), [("0.005", 5), ("0.007", 7)])
def test_credits_charge_configured_price_once_and_refuse_before_reading(
    monkeypatch, tmp_path, price, units,
):
    reader = Reader()
    configured, ledger, workspace, key = _credit_app(monkeypatch, tmp_path, reader, price)
    c = TestClient(configured[0])
    body = {"url": "acme.com", "request_id": "contact-1"}
    headers = {"Authorization": f"Bearer {key}"}
    assert c.post("/credits/v1/find", json=body).status_code == 401
    assert c.post("/credits/v1/find", json=body, headers=headers).status_code == 402
    assert reader.urls == []
    ledger.grant("x402", "paid-1", workspace, 20, 2)
    paid = c.post("/credits/v1/find", json=body, headers=headers)
    assert paid.status_code == 200, paid.text
    assert paid.json()["receipt"]["credits_charged"] == units
    assert paid.json()["receipt"]["price_usd"] == price
    reads = len(reader.urls)
    again = c.post("/credits/v1/find", json=body, headers=headers)
    assert again.status_code == 200 and again.headers["x-inferrail-recovered"] == "1"
    assert len(reader.urls) == reads and ledger.balance(workspace) == 20 - units
    market = c.post("/market/v1/find", json={**body, "request_id": "market-1"},
                    headers={"X-RapidAPI-Proxy-Secret": SECRET})
    assert market.status_code == 200 and market.headers["x-rapidapi-billing"] == "results=1"
    assert ledger.balance(workspace) == 20 - units  # marketplace never also spends credits


@pytest.mark.parametrize("price", ["0.0055", "0.0001"])
def test_fractional_credit_price_leaves_contact_finder_unmounted(monkeypatch, tmp_path, price):
    configured, *_ = _credit_app(monkeypatch, tmp_path, Reader(), price)
    assert configured is None


@pytest.mark.parametrize("reader", [Reader(pages={"https://acme.com/": "Hi"}),
                                    Reader(refuse="blocked_by_robots")])
def test_credits_release_the_hold_when_contacts_cannot_be_delivered(monkeypatch, tmp_path, reader):
    configured, ledger, workspace, key = _credit_app(monkeypatch, tmp_path, reader)
    ledger.grant("x402", "paid-1", workspace, 20, 2)
    c = TestClient(configured[0])
    r = c.post("/credits/v1/find", json={"url": "acme.com"},
               headers={"Authorization": f"Bearer {key}"})
    assert r.status_code != 200 and r.json()["charged"] is False
    assert ledger.balance(workspace) == 20


def test_non_html_pages_count_toward_the_fetch_budget(tmp_path):
    class MixedReader(Reader):
        async def fetch(self, url):
            result = await super().fetch(url)
            if url.endswith("/binary"):
                result.content_type = "text/plain"
            return result

    reader = MixedReader(pages={
        "https://acme.com/": '<a href="/binary">File</a><a href="/next">Next</a>',
        "https://acme.com/binary": "binary",
        "https://acme.com/next": '<a href="/last">More</a>',
        "https://acme.com/last": "sales@acme.com",
    })
    _, r = call(tmp_path, reader, {"url": "acme.com", "max_pages": 3})
    assert len(reader.urls) == 3 and r.status_code == 404
