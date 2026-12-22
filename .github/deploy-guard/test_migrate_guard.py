"""Tests that only CI-passed commits on main migrate production (run: python3 -m unittest discover -s .github/deploy-guard)."""

import pathlib
import unittest

import yaml

from test_deploy_guard import evaluate

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / "workflows"


def context(event_name, ref="refs/heads/main"):
    return {"github": {"event_name": event_name, "ref": ref}}


class MigrateGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]
        cls.migrate = yaml.safe_load((WORKFLOWS / "migrate.yml").read_text())

    def test_only_ci_or_a_manual_run_starts_migrate(self):
        # YAML 1.1 parses the bare key `on` as True.
        self.assertEqual(set(self.migrate[True]), {"workflow_call", "workflow_dispatch"})

    def test_migrate_waits_for_every_other_ci_job(self):
        self.assertEqual(set(self.ci["migrate"]["needs"]), set(self.ci) - {"migrate"})

    def test_ci_migrates_only_on_push_to_main(self):
        guard = self.ci["migrate"]["if"]
        self.assertTrue(evaluate(guard, context("push")))
        self.assertFalse(evaluate(guard, context("workflow_dispatch")))
        self.assertFalse(evaluate(guard, context("pull_request", "refs/pull/1/merge")))

    def test_manual_run_migrates_only_from_main(self):
        for job in ("migrate-staging", "migrate-prod"):
            guard = self.migrate["jobs"][job]["if"]
            self.assertTrue(evaluate(guard, context("workflow_dispatch")))
            self.assertFalse(evaluate(guard, context("workflow_dispatch", "refs/heads/feature")))

    def test_manual_run_checks_ci_before_anything_else(self):
        first = self.migrate["jobs"]["migrate-staging"]["steps"][0]
        self.assertEqual(first["if"], "github.event_name == 'workflow_dispatch'")
        self.assertIn("workflows/ci.yml/runs", first["run"])
        self.assertIn("migrate-staging", self.migrate["jobs"]["migrate-prod"]["needs"])


if __name__ == "__main__":
    unittest.main()
