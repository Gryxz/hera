# VISIBLE regression check: must pass BEFORE the change and AFTER it (kind = "regression").
# It guards what already works, so a "fix" that breaks existing behaviour is caught.
from textkit import word_count


def test_word_count_unchanged():        # R-4
    assert word_count("one two  three") == 3
