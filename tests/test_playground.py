"""Tests for src/codepilot/playground.py (Issue #6)."""
from src.codepilot import playground


def test_average_of_values():
    assert playground.testArithmetic([1, 2, 3, 4, 5]) == 3


def test_empty_array_does_not_raise():
    assert playground.testArithmetic([]) == 0
