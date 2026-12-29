"""Offline tests: uv run --with pytest pytest"""

import pytest

from platefinder import SiteProblem, problem_with, read_result, stop_if_challenged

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
