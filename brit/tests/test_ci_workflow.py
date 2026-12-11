from pathlib import Path

import yaml
from django.conf import settings
from django.test import SimpleTestCase

WORKFLOWS_DIR = Path(settings.BASE_DIR) / ".github" / "workflows"


def _load_ci_workflow():
    return yaml.safe_load((WORKFLOWS_DIR / "ci.yml").read_text())


class CiAndDeployWorkflowTests(SimpleTestCase):
    def test_ci_workflow_unifies_lint_assets_test_and_deploy(self):
        workflow = _load_ci_workflow()
        jobs = workflow["jobs"]

        self.assertEqual(
            set(jobs.keys()),
            {"lint", "verify-assets", "test", "deploy"},
        )
        self.assertFalse((WORKFLOWS_DIR / "deploy.yml").exists())
        self.assertFalse((WORKFLOWS_DIR / "assets.yml").exists())

    def test_workflow_uses_least_privilege_permissions(self):
        workflow = _load_ci_workflow()

        self.assertEqual(workflow.get("permissions"), {"contents": "read"})
        self.assertEqual(
            workflow["jobs"]["deploy"].get("permissions"),
            {"contents": "write"},
        )

    def test_deploy_gates_on_all_ci_jobs_and_main_push_or_dispatch(self):
        workflow = _load_ci_workflow()
        deploy = workflow["jobs"]["deploy"]

        self.assertEqual(
            set(deploy["needs"]),
            {"lint", "verify-assets", "test"},
        )
        condition = deploy["if"]
        self.assertIn("refs/heads/main", condition)
        self.assertIn("push", condition)
        self.assertIn("workflow_dispatch", condition)

    def test_deploy_serializes_pushes_and_merges_exact_tested_sha(self):
        workflow = _load_ci_workflow()
        deploy = workflow["jobs"]["deploy"]

        concurrency = workflow["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "ci-${{ github.event.pull_request.number || github.ref }}",
        )
        self.assertEqual(
            concurrency["cancel-in-progress"],
            "${{ github.event_name == 'pull_request' }}",
        )
        self.assertNotIn("concurrency", deploy)

        merge_step = deploy["steps"][-1]
        self.assertEqual(
            merge_step["env"]["TARGET_SHA"],
            "${{ github.sha }}",
        )
        script = merge_step["run"]
        self.assertNotIn("git merge --ff-only origin/main", script)
        self.assertIn('git merge --ff-only "$TARGET_SHA"', script)
        self.assertIn(
            'git merge-base --is-ancestor "$TARGET_SHA" origin/deploy', script
        )
        self.assertIn('git merge-base --is-ancestor "$TARGET_SHA" origin/main', script)
        self.assertIn("git push origin deploy", script)

    def test_makefile_js_test_globs_match_ci_verify_assets(self):
        workflow = _load_ci_workflow()
        verify_assets = workflow["jobs"]["verify-assets"]
        ci_js_step = next(
            step["run"]
            for step in verify_assets["steps"]
            if "node --test" in step.get("run", "")
        )
        makefile = (Path(settings.BASE_DIR) / "Makefile").read_text()
        makefile_js_line = next(
            line for line in makefile.splitlines() if "node --test" in line
        )

        ci_globs = sorted(tok for tok in ci_js_step.split() if ".test.mjs" in tok)
        make_globs = sorted(
            tok for tok in makefile_js_line.split() if ".test.mjs" in tok
        )
        self.assertTrue(ci_globs)
        self.assertEqual(make_globs, ci_globs)
