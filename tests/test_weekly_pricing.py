"""The unattended weekly run: dry run writes nothing, one bad bottle doesn't
stop the rest, a useless run exits non-zero, and no request can hang."""
import inspect
import os
import re
import sys

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused")

import db  # noqa: E402
import pipeline  # noqa: E402


@pytest.fixture
def run(monkeypatch):
    calls = {"saved": [], "init": 0}
    bottles = [{"bottle_id": i, "name": i, "category": "bourbon", "proof": "", "paid": "",
                "msrp": "", "pick_premium": "", "wooden_cork_url": f"https://x/{i}"}
               for i in ("a", "b")]
    prices = {"https://x/a": 50.0, "https://x/b": 70.0}
    monkeypatch.setattr(db, "get_all_active_for_pricing", lambda: bottles)
    monkeypatch.setattr(db, "init_db", lambda: calls.__setitem__("init", calls["init"] + 1))
    monkeypatch.setattr(db, "append_price_history", lambda **kw: calls["saved"].append(kw["bottle_id"]))
    monkeypatch.setattr(pipeline, "SOURCES", [(
        "wooden_cork", "Fake", lambda url: (prices[url], "USD") if url in prices else None)])

    def go(*args):
        monkeypatch.setattr(sys, "argv", ["pipeline.py", *args])
        pipeline.main()
    go.calls, go.prices = calls, prices
    return go


def test_normal_run_saves_every_priced_bottle(run):
    run()
    assert run.calls == {"saved": ["a", "b"], "init": 1}


def test_dry_run_writes_nothing(run):
    run("--dry-run")
    assert run.calls == {"saved": [], "init": 0}


def test_one_failing_bottle_does_not_stop_the_rest(run, monkeypatch):
    def save(**kw):
        if kw["bottle_id"] == "a":
            raise RuntimeError("connection lost")
        run.calls["saved"].append(kw["bottle_id"])
    monkeypatch.setattr(db, "append_price_history", save)
    with pytest.raises(SystemExit) as e:
        run()
    assert e.value.code == 1 and run.calls["saved"] == ["b"]


def test_a_run_that_prices_nothing_fails(run):
    run.prices.clear()
    with pytest.raises(SystemExit) as e:
        run()
    assert e.value.code == 1 and run.calls["saved"] == []


def test_every_request_has_a_timeout():
    calls = re.findall(r"requests\.get\([^\n]*", inspect.getsource(pipeline))
    assert calls and all("timeout=" in c for c in calls), calls
