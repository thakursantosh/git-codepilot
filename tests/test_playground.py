from src.codepilot import playground


def test_arithmetic_average_of_values():
    assert playground.testArithmetic([1, 2, 3, 4, 5]) == 3


def test_arithmetic_empty_list_returns_zero_instead_of_raising():
    assert playground.testArithmetic([]) == 0
