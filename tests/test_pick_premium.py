"""Store-pick premium: name detection and per-bottle override (no DB needed)."""
import os

import pytest

# pipeline imports db, which refuses to import without a DATABASE_URL. Nothing
# here connects, so a placeholder is enough when no .env is present.
os.environ.setdefault("DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused")

import db  # noqa: E402
import pipeline  # noqa: E402


@pytest.mark.parametrize("name", [
    "Colonel E.H. Taylor Single Barrel Bottled in Bond (Sazerac Barrel Select Texas Select store pick)",
    "Eagle Rare 10 Year Single Barrel Select (The Whiskey House Store Pick, Barrel #045)",
    "Blanton's Gold Edition (Sazerac Barrel Select, BevMo! by gopuff Barrel #2)",
    "Weller Full Proof Private Barrel",
    "Four Roses Single Barrel Hand-Picked by Spec's",
])
def test_store_pick_names_get_default_premium(name):
    assert pipeline.pick_premium({"name": name, "pick_premium": ""}) == (
        pipeline.STORE_PICK_PREMIUM, "store pick (name)")


@pytest.mark.parametrize("name", [
    "Blanton's Original Single Barrel Bourbon",
    "Weller Single Barrel",
    "New Grove Savoir Faire Single Cask Rum Vintage 2009 #414 (The Navigator 2021)",
    "Evan Williams Single Barrel Vintage Bourbon Bourbon Nation Collegiate Edition (TCU)",
])
def test_standard_bottles_get_no_premium(name):
    assert pipeline.pick_premium({"name": name, "pick_premium": ""})[0] is None


def test_override_replaces_detection():
    pick = "Eagle Rare 10 (Store Pick, Barrel #045)"
    assert pipeline.pick_premium({"name": pick, "pick_premium": "1.35"}) == (1.35, "override")
    # 1.0 switches the premium off for a detected pick...
    assert pipeline.pick_premium({"name": pick, "pick_premium": "1"})[0] is None
    # ...and an override applies to a pick the name doesn't reveal.
    assert pipeline.pick_premium({"name": "Weller Full Proof", "pick_premium": "1.1"})[0] == 1.1


def test_normalize_pick_premium():
    assert db.normalize_pick_premium("") is None
    assert db.normalize_pick_premium(None) is None
    assert db.normalize_pick_premium(" 1.25 ") == 1.25
    for bad in ("0", "-1", "abc"):
        with pytest.raises(ValueError):
            db.normalize_pick_premium(bad)
