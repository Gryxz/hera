# VISIBLE checks: the implementer model may read these. Native pytest, so they run inside pytest.
# One check is one test function; HERA names it in SPEC.toml by file + function name.
import pytest

from textkit import slugify


def test_basic():                       # R-1
    assert slugify("Hello, World!") == "hello-world"


def test_runs_collapse():               # R-2
    assert slugify("a  --  b") == "a-b"


def test_nothing_left_raises():         # R-3
    with pytest.raises(ValueError):
        slugify("")
