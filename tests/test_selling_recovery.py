from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import selling_history as history
from app import selling_policy
from app.dhan import BrokerError
from app.selling_replay import replay_dataset
from app.store import Store
from test_directional_adjustment import fixture, DAY
from test_selling_oi import settings


def offline(*args):
    raise AssertionError("Unexpected network operation")


def setup(monkeypatch):
    data, req = fixture()
    req.settings = settings(auto_risk=6000, max_daily_loss=6000, auto_max_slippage=2)
    data.source = "dhan_fixed"
    for b in data.options:
        b.volume = 100
    rich = data.model_copy(deep=True)
    expiry = rich.options[0].expiry
    rich.metadata = dict(expiry=str(expiry), lot_size=65)
    for b in rich.options:
        b.oi = 100
    monkeypatch.setattr(
        selling_policy, "signal", lambda *a, **kw: (data.spot[10].timestamp, dict(bias="bearish"))
    )
    return data, req, rich, expiry


def run(data, req):
    events = []

    def log(*args):
        events.append(args)

    cancel = lambda: False
    loader = history.option_loader(None, offline, req, cancel, log)
    report = replay_dataset(data, req, log, cancel, option_loader=loader)
    assert events[-1][:2] == (1, 1)
    return report["days"][0]


def test_exact_join_preserves_price_and_missing_minutes(monkeypatch):
    data, req, rich, expiry = setup(monkeypatch)
    original = data.options[0]
    rich.options[0].close = 4
    rich.options.pop(1)
    data.options[2].oi = 77
    out, n = history.attach_oi(data.options, rich, DAY, expiry)
    assert n == len(data.options) - 2 and original.oi is None
    assert out[0].close == original.close and out[0].oi == 100
    assert out[1].oi is None and out[2].oi == 77
    rich.options[0].expiry += timedelta(days=7)
    with pytest.raises(ValueError, match="another expiry"):
        history.attach_oi(data.options, rich, DAY, expiry)


def test_normal_replay_uses_saved_expiry_and_oi(monkeypatch):
    data, req, rich, expiry = setup(monkeypatch)

    def cached(*args, **kwargs):
        assert kwargs["selected"] == expiry
        return rich

    monkeypatch.setattr(history, "load_history", cached)
    row = run(data, req)
    assert row["status"] == "closed" and row["oi_history"]["added"] == len(data.options)
    assert row["expiry"] == str(expiry) and all(b.oi is None for b in data.options)
    monkeypatch.setattr(history, "load_history", offline)
    assert run(rich, req)["status"] == "closed"


def test_nearest_requires_opt_in(monkeypatch):
    data, req, rich, expiry = setup(monkeypatch)
    for b in data.options:
        b.expiry += timedelta(days=7)
    monkeypatch.setattr(history, "load_history", lambda *a, **kw: rich)
    assert "another expiry" in run(data, req)["reason"]
    req.use_nearest_oi = True
    row = run(data, req)
    assert row["status"] == "closed" and row["expiry"] == str(expiry)
    assert row["oi_history"]["original_expiry"] == str(expiry + timedelta(days=7))


def test_unauthorized_preserves_signal_and_csv_is_offline(monkeypatch):
    data, req, rich, expiry = setup(monkeypatch)

    def expired(*args, **kw):
        raise BrokerError("Dhan HTTP 401")

    monkeypatch.setattr(history, "load_history", expired)
    row = run(data, req)
    assert row["status"] == "incomplete" and "Connection" in row["reason"]
    assert row["bias"] == "bearish" and row["expiry"] == str(expiry)
    monkeypatch.setattr(history, "load_history", offline)
    data.source = "csv"
    assert run(data, req)["status"] == "incomplete"


def test_second_expiry_uses_week_two_and_cached_result(tmp_path, monkeypatch):
    original, req, rich, expiry = setup(monkeypatch)
    storage = SimpleNamespace(store=Store(tmp_path))
    contracts = {(b.strike, b.option_type): dict(lot_size=b.lot_size) for b in rich.options}

    class Catalog:
        def __init__(self, *a):
            self.summaries = [dict(sha256="test", master_date="2026-11-25")]

        def selected(self, day, prior, selected):
            assert selected == expiry
            return 2, contracts

    monkeypatch.setattr(history, "NiftyContractMaster", Catalog)

    def fake(client, request, *args):
        assert (request.expiry_code, request.expiry_flag, request.strike_range) == (2, "WEEK", 3)
        return rich

    monkeypatch.setattr(history, "download_history", fake)

    def load(broker):
        return history.load_history(
            storage,
            broker,
            DAY,
            original.daily,
            lambda: False,
            lambda *a: None,
            selected=expiry,
            spot_rows=original.spot,
        )

    assert load(lambda: object()).metadata["series"] == 2
    cached = load(offline)
    assert cached.options == rich.options
    assert cached.metadata["expiry"] == str(expiry)


def test_fixed_oi_matches_session_prices_and_rejects_conflicts(tmp_path, monkeypatch):
    original, req, rich, expiry = setup(monkeypatch)
    storage = SimpleNamespace(store=Store(tmp_path))
    first = original.options[0]
    rich.metadata["catalog"] = dict(sha256="digest", master_date="2026-11-25")

    class Catalog:
        def __init__(self, *a):
            self.summaries = [rich.metadata["catalog"]]

        def selected(self, *a):
            return 2, {(first.strike, first.option_type): dict(lot_size=65, exchange_contract_id="4242")}

    monkeypatch.setattr(history, "NiftyContractMaster", Catalog)

    class Fake:
        def call(self, method, path, payload, group):
            assert payload["securityId"] == "4242" and payload["oi"] and path == "/charts/intraday"
            return dict(
                timestamp=[first.timestamp.timestamp()],
                open=[first.open],
                high=[first.high],
                low=[first.low],
                close=[first.close],
                open_interest=[12345],
            )

    def read(client, bar):
        return history.exact_oi(storage, client, DAY, expiry, rich, [bar], lambda: False, lambda *args: None)[
            0
        ]

    assert read(Fake, first).oi == 12345
    assert read(offline, first).oi == 12345 and first.oi is None
    with pytest.raises(ValueError, match="Conflicting exact history"):
        read(offline, first.model_copy(update={"low": first.low - 1}))


def test_blocked_nearest_does_not_label_original_as_nearest(monkeypatch):
    data, req, rich, expiry = setup(monkeypatch)
    req.use_nearest_oi = True

    def expired(*args, **kw):
        raise BrokerError("Dhan HTTP 401")

    monkeypatch.setattr(history, "load_history", expired)
    row = run(data, req)
    assert row["status"] == "incomplete" and "expiry" not in row
    assert "Connection" in row["reason"]
