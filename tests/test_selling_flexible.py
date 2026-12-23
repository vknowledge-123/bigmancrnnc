from types import SimpleNamespace
import pytest

from app import selling_policy as policy, selling_replay as replay
from app.selling_live import prepare
from app.models import StartRequest
from test_directional_adjustment import fixture, DAY
from test_selling_oi import settings
from test_selling_strikes import around_spot


@pytest.mark.parametrize("bias", ["bullish", "bearish"])
def test_scores_falling_premium_and_oi_without_veto(bias):
    chain, ctx, kind = around_spot(bias)
    s = settings(auto_strike_mode="atm")
    q = chain[25850, kind]
    q.update(change=-50, premium_change=-2)
    pick = lambda: policy.choose(chain, ctx, bias, s, flexible=True)[0][0]
    good = pick()
    assert good["evidence"]["oi_score"] < 0 < good["evidence"]["premium_score"]
    assert not policy.choose(chain, ctx, bias, s)[0]
    q["premium_change"] = 2
    assert pick()["score"] < good["score"]
    q.update(change=50, premium_change=-2)
    assert pick()["score"] > good["score"]
    q["oi"] = None
    assert not policy.choose(chain, ctx, bias, s, flexible=True)[0]


def test_relative_limits_and_reserve():
    assert [policy.entry_allowance(x) for x in (10, 150, 1500)] == [0.50, 1.5, 3]
    s = settings()
    v = policy.amounts(
        [dict(side=1, strike=25050, role="a"), dict(side=-1, strike=25000, role="b")],
        dict(a=300, b=325),
        65,
        s,
        dict(a=3, b=3),
    )
    assert v["reserve"] == 390 and v["risk"] == 25 * 65 + 390


def sample(monkeypatch, delay=0, start=1):
    ds, req = fixture()
    req.test_flexible_entry = True
    req.settings = settings(auto_strike_mode="atm", auto_risk=6000)
    stamp = ds.spot[start].timestamp
    audit = dict(
        bias="bearish",
        mode="price_action",
        stage="confirmed",
        confirmation_level=25005,
        signal_time=stamp.isoformat(),
    )
    monkeypatch.setattr(policy, "signal", lambda *a, **kw: (stamp, audit))
    for b in ds.options:
        b.oi = 1000
        b.volume = 100
        if b.option_type == "CE":
            b.strike = 25000 if b.strike == 25150 else 25050
            b.close = b.open = 100 if b.strike == 25000 else 80
            if b.strike == 25050 and stamp <= b.timestamp < stamp + delay * policy.MINUTE:
                b.open += 2
            b.high = b.open
            b.low = b.close
    return ds, req


def run(ds, req, loader=None):
    return replay.replay_dataset(ds, req, lambda *a: None, lambda: False, option_loader=loader)


@pytest.mark.parametrize("delay", [0, 1, 2, 3, 4])
def test_retry_exact_window_and_frozen_signal(monkeypatch, delay):
    ds, req = sample(monkeypatch, delay)
    seen = []

    def load(original, day, bars, stamp):
        seen.append(stamp)
        return bars, {}

    result = run(ds, req, load)
    day = result["days"][0]
    assert len(seen) == 1 and day["variant"] == "F"
    assert result["entry_trial"]["metrics"]["E"]["trades"] == 0
    assert req.settings.auto_risk == 6000 and result["settings"]["auto_risk"] == 3000
    assert len(day["entry_attempts"]) == min(4, delay + 1)
    first = day["entry_attempts"][0]
    assert first["oi_change"] is None and first["evidence"]["oi_score"] == 0
    assert first["trend_source"] == "Confirmed Nifty price action"
    if delay == 4:
        assert day["status"] == "skipped" and "exceeds" in day["reason"]
    else:
        assert day["status"] == "closed", day["reason"]
        assert day["locked"]["risk"] <= 3000
        assert day["entry_time"][11:19] == f"09:{16 + delay}:01"
        assert day["entry_confirmation"]["signal_time"][11:19] == "09:16:00"
        assert day["entry_greeks"]["candle_start"] == ds.spot[delay].timestamp.isoformat()


def test_invalidation_and_missing_data(monkeypatch):
    ds, req = sample(monkeypatch, 2)
    ds.spot[1].close = 25006
    d = run(ds, req)["days"][0]
    assert d["status"] == "skipped" and "lost" in d["reason"]
    ds.spot[1].close = 25000
    for b in ds.options:
        if b.strike == 25000 and b.timestamp == ds.spot[0].timestamp:
            b.oi = None
    result = run(ds, req)
    assert result["days"][0]["status"] == "incomplete" and result["entry_trial"]["excluded"] == [str(DAY)]


def test_no_future_data_or_override_after_ema(monkeypatch):
    ds, req = sample(monkeypatch, start=21)
    d = run(ds, req)["days"][0]
    assert d["entry_attempts"][0]["trend_source"] == "9/21 EMA"
    for b in ds.options:
        if b.timestamp >= ds.spot[21].timestamp:
            b.oi = 1
    assert run(ds, req)["days"][0]["selection"] == d["selection"]
    req.test_flexible_entry = False
    strict = run(ds, req)
    assert "entry_trial" not in strict and strict["days"][0]["variant"] == "E"


def test_no_trial_live_authorization(monkeypatch):
    ds, req = sample(monkeypatch)
    row = run(ds, req)
    row["scores"] = {k: dict(metrics={"E": dict(trades=1)}) for k in ["development", "validation"]}
    ex = SimpleNamespace(store=SimpleNamespace(get=lambda *a: row))
    request = StartRequest(
        mode="live", settings=row["settings"], expiry="2026-12-01", live_confirmation="LIVE"
    )
    with pytest.raises(ValueError, match="comparison"):
        prepare(ex, request, None, None, None)
