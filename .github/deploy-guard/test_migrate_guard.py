"""Tests that only CI-passed commits on main migrate production (run: python3 -m unittest discover -s .github/deploy-guard)."""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

from test_deploy_guard import evaluate

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / "workflows"

# Answers `gh api <runs url> --jq <filter>` from $CI_RUNS, narrowing only by the
# query parameters it is given, as GitHub does.
FAKE_GH = """#!/usr/bin/env python3
import json, os, subprocess, sys
from urllib.parse import parse_qsl, urlsplit

url, jq = sys.argv[2], sys.argv[sys.argv.index("--jq") + 1]
assert urlsplit(url).path == "repos/alexsiri7/kindred/actions/workflows/ci.yml/runs", url
wanted = dict(parse_qsl(urlsplit(url).query))
runs = [r for r in json.loads(os.environ["CI_RUNS"]) if all(r[k] == v for k, v in wanted.items())]
sys.exit(subprocess.run(["jq", "-r", jq], input=json.dumps({"workflow_runs": runs}), text=True).returncode)
"""


def ci_run(**overrides):
    return {"head_sha": "abc123", "branch": "main", "status": "success", "event": "push", **overrides}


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

    def test_push_to_main_reaches_both_jobs_with_secrets(self):
        # A called workflow sees its caller's event and ref.
        for job in ("migrate-staging", "migrate-prod"):
            self.assertTrue(evaluate(self.migrate["jobs"][job]["if"], context("push")))
        self.assertEqual(self.ci["migrate"]["secrets"], "inherit")

    def test_manual_run_migrates_only_from_main(self):
        for job in ("migrate-staging", "migrate-prod"):
            guard = self.migrate["jobs"][job]["if"]
            self.assertTrue(evaluate(guard, context("workflow_dispatch")))
            self.assertFalse(evaluate(guard, context("workflow_dispatch", "refs/heads/feature")))

    def test_manual_run_checks_ci_before_anything_else(self):
        first = self.migrate["jobs"]["migrate-staging"]["steps"][0]
        self.assertEqual(first["if"], "github.event_name == 'workflow_dispatch'")
        self.assertIn("migrate-staging", self.migrate["jobs"]["migrate-prod"]["needs"])

    def ci_check_passes(self, *runs):
        script = self.migrate["jobs"]["migrate-staging"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as bin_dir:
            gh = pathlib.Path(bin_dir, "gh")
            gh.write_text(FAKE_GH)
            gh.chmod(0o755)
            env = {
                "PATH": bin_dir + os.pathsep + os.environ["PATH"],
                "GITHUB_REPOSITORY": "alexsiri7/kindred",
                "GITHUB_SHA": "abc123",
                "CI_RUNS": json.dumps(runs),
            }
            result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(result.stderr, "")
        return result.returncode == 0

    def test_manual_run_passes_the_ci_check_after_successful_ci(self):
        self.assertTrue(self.ci_check_passes(ci_run()))
        self.assertTrue(self.ci_check_passes(ci_run(event="workflow_dispatch")))

    def test_manual_run_fails_the_ci_check_without_successful_ci_on_main(self):
        self.assertFalse(self.ci_check_passes())
        for other in (
            {"status": "failure"},
            {"head_sha": "def456"},
            {"branch": "feature"},
            {"event": "pull_request"},  # a fork's branch can also be named main
        ):
            with self.subTest(other):
                self.assertFalse(self.ci_check_passes(ci_run(**other)))


if __name__ == "__main__":
    unittest.main()
