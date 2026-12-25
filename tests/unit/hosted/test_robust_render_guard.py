"""Robust Read's render margin guard: renders pause for the day once they stop paying for
themselves (fewer than 2 x cost / price of the day's renders sold), so supplier spend can't
outrun revenue whatever the renderer's free allowance."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("x402")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_robust_read import PAY_TO, ROOT, Reader, _load, _read, adapters, robust  # noqa: E402


async def test_rendering_pauses_for_the_day_once_renders_stop_paying_for_themselves():
    # $0.0011 a render at $0.009 a sale breaks even at 12% sold; the guard's floor is 2x that.
    outcomes = iter([200] * 2 + [422] * 18 + [200] * 10)

    async def renderer(url):
        if next(outcomes) == 200:
            return 200, {"content_markdown": "word " * 80, "title": "T", "final_url": url}
        return 422, {"error": "bot_check", "charged": False}

    budget = robust.RenderBudget(renderer, daily_max=200, min_sample=20, min_yield=0.24)
    delivered, events = 0, []
    for _ in range(25):
        status, _, ev = await _read("https://walled.example/", Reader(refuse="upstream_status"),
                                    adapters([]), budget)  # fmt: skip
        delivered += status == 200
        events += ev
    assert budget.used == 20 and budget.delivered == 2 and delivered == 2  # 10% sold: paused
    assert ("robust", "render_paused_low_yield") in events
    assert events.count(("robust", "render_attempt")) == 20
    assert events.count(("robust", "render_failed")) == 18
    budget._day = "1970-01-01"  # a new UTC day starts the measurement over
    status, _, _ = await _read("https://walled.example/", Reader(refuse="upstream_status"),
                               adapters([]), budget)  # fmt: skip
    assert status == 200 and budget.used == 1 and budget.delivered == 1


async def test_a_profitable_day_keeps_rendering_up_to_the_cap():
    async def renderer(url):
        return 200, {"content_markdown": "word " * 80, "title": "T", "final_url": url}

    budget = robust.RenderBudget(renderer, daily_max=30, min_sample=20, min_yield=0.24)
    for _ in range(30):
        status, _, _ = await _read("https://spa.example/", Reader(refuse="no_readable_content"),
                                   adapters([]), budget)  # fmt: skip
        assert status == 200
    assert not budget.paused and budget.used == 30
    _, row, events = await _read("https://spa.example/", Reader(refuse="no_readable_content"),
                                 adapters([]), budget)  # fmt: skip
    assert row["error"] == "no_readable_content" and ("robust", "render_budget_used") in events


def test_the_margin_floor_is_twice_cost_over_price(tmp_path, monkeypatch):
    cohost = _load("budget_gateway_cohost_guard", ROOT / "hosted" / "budget_gateway" / "cohost.py")

    class Hosted:
        public_base_url = "https://h.test/hosted"
        x402_network = "eip155:84532"
        x402_pay_to = "0x" + "1" * 40
        data_dir = str(tmp_path / "hosted")

    built = []

    class Recording(robust.RenderBudget):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            built.append(self)

    fake_robust = SimpleNamespace(**{k: getattr(robust, k) for k in dir(robust)
                                     if not k.startswith("__")})  # fmt: skip
    fake_robust.RenderBudget = Recording
    renderer_mod = SimpleNamespace(from_env=lambda mod, e: (lambda url: None))
    real_load = cohost._load
    monkeypatch.setattr(cohost, "_load", lambda name, path: {
        "web_read_apify_renderer": renderer_mod, "web_read_robust": fake_robust,
    }.get(name) or real_load(name, path))  # fmt: skip
    env = {"ROBUST_PAY_TO": PAY_TO, "ROBUST_X402": "1", "ROBUST_RETRY_SECRET": "r" * 32,
           "READ_RENDERER_APIFY_TOKEN": "t", "READ_RENDERER_ACTOR": "a",
           "ROBUST_RENDER_DAILY_MAX": "100"}  # fmt: skip
    assert cohost.robust_read_from_env(Hosted, env=env) is not None
    (budget,) = built
    assert budget.daily_max == 100 and budget.min_sample == 20
    assert abs(budget.min_yield - 2 * 0.0011 / 0.009) < 1e-9  # 24.4%: twice break-even
    built.clear()
    assert cohost.robust_read_from_env(Hosted, env={**env, "ROBUST_RENDER_COST_USD": "0.0017"})
    assert abs(built[0].min_yield - 2 * 0.0017 / 0.009) < 1e-9  # a paid-plan compute rate
    # Sold for bundle credits with 1,000 bonus per 1,000 paid, a result earns half the price:
    # the floor follows what a sold result earns at the least, not the list price.
    built.clear()
    Hosted.x402_bundle_credits, Hosted.x402_bundle_bonus_credits = 1000, 1000
    cohost.robust_read_from_env(Hosted, env=env, credits=object())
    assert abs(built[0].min_yield - 2 * 0.0011 / 0.0045) < 1e-9  # 48.9%
    # A bonus that would sell renders below cost drops only the credits rail; x402 and MPP keep
    # selling at the full price, with the full-price floor.
    built.clear()
    Hosted.x402_bundle_credits, Hosted.x402_bundle_bonus_credits = 1000, 1000
    cheap = {**env, "ROBUST_PRICE_USD": "0.002"}  # half of it, $0.001, is below $0.0011
    assert cohost.robust_read_from_env(Hosted, env=cheap, credits=object()) is not None
    assert abs(built[0].min_yield - min(1.0, 2 * 0.0011 / 0.002)) < 1e-9


async def test_the_days_counts_survive_a_restart(tmp_path):
    # A redeploy must not reset the cap or the yield measurement.
    state = tmp_path / "render_budget.json"

    async def walled(url):
        return 422, {"error": "bot_check", "charged": False}

    first = robust.RenderBudget(walled, daily_max=3, state_path=state)
    for _ in range(3):
        await first("https://walled.example/")
    restarted = robust.RenderBudget(walled, daily_max=3, state_path=state)
    assert restarted.used == 3
    status, row = await restarted("https://walled.example/")
    assert (status, row["error"]) == (503, "render_budget_used")  # still capped after restart
    restarted.record_delivery()
    assert robust.RenderBudget(walled, daily_max=3, state_path=state).delivered == 1


async def test_yesterdays_counts_do_not_carry_over(tmp_path):
    state = tmp_path / "render_budget.json"
    state.write_text('{"day": "1970-01-01", "used": 99, "delivered": 0}')

    async def ok(url):
        return 200, {"content_markdown": "x"}

    budget = robust.RenderBudget(ok, daily_max=5, state_path=state)
    status, _ = await budget("https://a.example/")
    assert status == 200 and budget.used == 1


async def test_an_unreadable_state_file_fails_closed_until_tomorrow(tmp_path):
    state = tmp_path / "render_budget.json"
    state.write_text("{not json")
    calls = []

    async def ok(url):
        calls.append(url)
        return 200, {"content_markdown": "x"}

    budget = robust.RenderBudget(ok, daily_max=5, state_path=state)
    status, row = await budget("https://a.example/")
    assert (status, row["error"]) == (503, "render_budget_used") and calls == []


async def test_a_state_that_cannot_be_written_means_no_render(tmp_path, monkeypatch):
    calls = []

    async def ok(url):
        calls.append(url)
        return 200, {"content_markdown": "x"}

    budget = robust.RenderBudget(ok, daily_max=5, state_path=tmp_path / "render_budget.json")

    def broken():
        raise OSError("disk full")

    monkeypatch.setattr(budget, "_save", broken)
    status, row = await budget("https://a.example/")
    assert (status, row["error"]) == (503, "render_budget_used")
    assert calls == [] and budget.used == 0
