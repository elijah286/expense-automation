"""Run the offline receipt, matching and report regression suites on a clean checkout."""
import os
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
os.environ["OPENAI_API_KEY"] = ""


def main():
    patterns = ("test_*receipt*.py", "test_match*.py", "test_payment*.py", "test_*date*.py",
                "test_qwen*.py", "test_classification*.py")
    files = sorted({p for pattern in patterns for p in TESTS.glob(pattern)})
    suite = unittest.TestSuite()
    for path in files:
        tests = unittest.defaultTestLoader.discover(str(TESTS), pattern=path.name)
        if not tests.countTestCases():
            raise RuntimeError(f"No tests discovered in {path.name}")
        suite.addTests(tests)
    if TESTS / "test_receipt_corpus.py" not in files:
        raise RuntimeError("Missing labeled receipt regression tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(f"### Receipt regressions ({sys.platform})\n"
                  f"{result.testsRun} tests across {len(files)} modules | {len(result.failures)} failures | "
                  f"{len(result.errors)} errors | {len(result.skipped)} skipped", file=output)
    return int(not result.wasSuccessful() or bool(result.skipped))


if __name__ == "__main__":
    sys.exit(main())
