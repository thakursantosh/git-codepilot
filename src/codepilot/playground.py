"""Demo file for CodePilot. We will create issues in github to make updates in this file for demo purposes."""


def testArithmetic(values):
    """Return the arithmetic average of values."""
    return sum(values) / len(values)

if __name__ == "__main__":
    print(f"Average of [1, 2, 3, 4, 5]: {testArithmetic([1, 2, 3, 4, 5])}")
    print(f"Average of []: {testArithmetic([])}")