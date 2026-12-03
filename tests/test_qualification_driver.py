"""Qualification cannot accept missing, skipped or failed mandatory checks."""

from contextlib import redirect_stderr
import importlib.util
import io
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location("qualification_driver", Path(__file__).resolve().parents[1] / "scripts/qualify_repository.py")
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)


def case(name, outcome="pass"):
    def run(self):
        if outcome == "skip":self.skipTest("platform fixture")
        if outcome == "fail":self.fail("fixture failed")
    cls = type(name, (unittest.TestCase,), {"__module__": __name__, "runTest": run})
    return cls()


class QualificationDriverTests(unittest.TestCase):
    def test_full_suite_runs_each_case_once_and_allows_only_nonmandatory_skips(self):
        required = unittest.TestSuite((case("Required"),))
        full = unittest.TestSuite((case("Required"), case("Additional"), case("Optional", "skip")))
        with redirect_stderr(io.StringIO()):result = driver.run_regressions(required, full=full)
        self.assertEqual(result.testsRun, 3)
        self.assertEqual(len(result.skipped), 1)

    def test_missing_or_empty_mandatory_cases_cannot_produce_qualification(self):
        with self.assertRaisesRegex(RuntimeError, "omits mandatory"):
            driver.run_regressions(unittest.TestSuite((case("Required"),)), full=unittest.TestSuite((case("Other"),)))
        with self.assertRaisesRegex(RuntimeError, "empty"):
            driver.run_regressions(unittest.TestSuite())

    def test_skipped_or_failing_mandatory_cases_refuse_both_run_modes(self):
        for outcome in ("skip", "fail"):
            for full in (False, True):
                with self.subTest(outcome=outcome, full=full), redirect_stderr(io.StringIO()):
                    required = unittest.TestSuite((case("Required", outcome),))
                    all_cases = unittest.TestSuite((case("Required", outcome), case("Extra"))) if full else None
                    with self.assertRaisesRegex(RuntimeError, "failed or skipped"):
                        driver.run_regressions(required, full=all_cases)
