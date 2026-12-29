"""Offline unit tests: uv run --with pytest pytest -q test_platefinder_unblocked.py"""

from datetime import datetime, timedelta

import pytest

from platefinder_unblocked import (
    CACHE_DAYS,
    SiteProblem,
    load_recent,
    problem_with,
    read_result,
    save,
    stop_if_challenged,
)

# Wording copied from the live results pages.
AVAILABLE = "Plate Type:\u00a0Passenger\nRequested Plate Number:\u00a0{}\nThis plate combination is available to request."
UNAVAILABLE = "Plate Type:\u00a0Passenger\nPlate Number:\u00a0{}\n\nSorry, this plate combination is not available."


@pytest.mark.parametrize("plate", ["GO 4 IT", "NY", "ABCDEFGH", "QXZ@7KVW", "ABC123"])
def test_allowed(plate):
    assert problem_with(plate, "passenger") is None


@pytest.mark.parametrize(
    "plate", ["A", "ABCDEFGHI", "JOE-1", "@JOE", "JOE@", "A@B@C", "ABC1234", "12345AB"]
)
def test_not_allowed(plate):
    assert problem_with(plate, "passenger")


def test_motorcycle_rules():
    assert problem_with("ABCDEF", "motorcycle") is None
    assert problem_with("ABCDEFG", "motorcycle")
    assert problem_with("AB@CD", "motorcycle")


def test_read_result():
    assert read_result(AVAILABLE.format("QX @ 7K"), "QX @ 7K") == "available"
    assert read_result(UNAVAILABLE.format("NEWYORK"), "NEWYORK") == "unavailable"


@pytest.mark.parametrize("text", [AVAILABLE.format("OTHER"), "Generic Error"])
def test_unexpected_page_is_never_a_result(text):
    with pytest.raises(SiteProblem):
        read_result(text, "NEWYORK")


def test_stops_when_challenged():
    with pytest.raises(SiteProblem, match="bot protection"):
        stop_if_challenged("Please enable JavaScript to view the page content.<br>Your support ID is: 123.")
    stop_if_challenged(AVAILABLE)


def test_cache_round_trip(tmp_path):
    path = tmp_path / "results.csv"
    save(path, "NEWYORK", "passenger", "available")
    save(path, "TAKEN", "passenger", "unavailable")
    save(path, "MOTO", "motorcycle", "unavailable")

    recent = load_recent(path, "passenger")
    assert set(recent) == {"NEWYORK", "TAKEN"}
    assert recent["NEWYORK"]["status"] == "available"
    assert recent["TAKEN"]["status"] == "unavailable"


def test_cache_ignores_stale_rows_and_other_types(tmp_path):
    path = tmp_path / "results.csv"
    old = (datetime.now() - timedelta(days=CACHE_DAYS + 1)).isoformat(timespec="seconds")
    now = datetime.now().isoformat(timespec="seconds")
    path.write_text(
        "plate,type,status,checked_at\n"
        f"OLD,passenger,available,{old}\n"
        f"WRONG,commercial,available,{now}\n",
        encoding="utf-8",
    )
    save(path, "NEW", "passenger", "unavailable")

    assert set(load_recent(path, "passenger")) == {"NEW"}


def test_missing_cache_is_empty(tmp_path):
    assert load_recent(tmp_path / "missing.csv", "passenger") == {}
