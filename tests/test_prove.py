"""The reproducible proof's installer demonstration keeps passing as skills and learning templates change."""
import importlib.util
import io
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("_prove_under_test", REPO / "scripts/prove.py")
prove = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prove)


class InstallerDemoTests(unittest.TestCase):
    def test_installer_demo_passes_against_the_current_sources(self):
        log = io.StringIO()
        try:
            result = prove.installer_demo(log)
        except RuntimeError as error:
            self.fail(str(error) + "\n" + log.getvalue()[-4000:])
        self.assertTrue(result["passed"])
        skills = len(list((REPO / "skills").glob("*/SKILL.md")))
        templates = len(list((REPO / "skills/self-improvement/templates").glob("*.md")))
        self.assertIn("every canonical skill (" + str(skills) + ") in each adapter", result["checks"])
        self.assertTrue(any(check.endswith(str(templates) + " started learning files equal to their templates")
                            for check in result["checks"]), result["checks"])


if __name__ == "__main__":
    unittest.main()
