"""Demo file for CodePilot."""


def testArithmetic(values):
    """Return the arithmetic average of values (0.0 for an empty input)."""
    if not values:
        return 0.0
    return sum(values) / len(values)

if __name__ == "__main__":
    print(f"Average of [1, 2, 3, 4, 5]: {testArithmetic([1, 2, 3, 4, 5])}")
    print(f"Average of []: {testArithmetic([])}")