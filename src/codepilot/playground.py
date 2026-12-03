"""Demo file for CodePilot. We will create issues in github to make updates in this file for demo purposes."""


def average(values):
    """Return the arithmetic average of values."""
    return sum(values) / len(values)

if __name__ == "__main__":
    print(f"Average of [1, 2, 3, 4, 5]: {average([1, 2, 3, 4, 5])}")
    print(f"Average of []: {average([])}")