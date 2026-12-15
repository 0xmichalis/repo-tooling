"""Exercise the actual reusable workflow's source, archive and promotion gates."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/docker-image.yml").read_text()
DIGEST = "sha256:" + "d" * 64
IMAGE_ID = "sha256:" + "c" * 64


def script(step):
    """Extract an inline block; actionlint separately validates the workflow."""
    marker = f"      - name: {step}\n"
    section = WORKFLOW.split(marker, 1)[1].split("\n      - ", 1)[0]
    lines = section.split("        run: |\n", 1)[1].splitlines()
    end = next((i for i, line in enumerate(lines) if line and not line.startswith("          ")), len(lines))
    return "\n".join(line[10:] for line in lines[:end])


class ImageWorkflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.trace = self.root / "trace"
        self.output = self.root / "output"
        self.summary = self.root / "summary"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.helper("docker", '''#!/usr/bin/env bash
printf 'docker %s\n' "$*" >> "$TRACE"
if [[ $1 == image && $2 == inspect ]]; then
  case $4 in
    '{{.Id}}') echo "$ACTUAL_ID" ;;
    *) echo "$ACTUAL_COMMIT" ;;
  esac
elif [[ $1 == buildx && $3 == inspect ]]; then
  printf '"%s"\n' "$READBACK_DIGEST"
fi
''')
        self.helper("gh", '''#!/usr/bin/env bash
printf 'gh %s\n' "$*" >> "$TRACE"
if [[ $2 == "repos/$GITHUB_REPOSITORY" ]]; then
  printf '%s\n' "$LIVE_BRANCH"
elif grep -q 'imagetools create' "$TRACE"; then
  printf '%s\n' "${POST_WRITE_COMMIT:-$CURRENT_COMMIT}"
else
  printf '%s\n' "$CURRENT_COMMIT"
fi
''')
        self.helper("cosign", '''#!/usr/bin/env bash
printf 'cosign %s\n' "$*" >> "$TRACE"
[[ "$SIGNATURE_VALID" == yes ]]
''')
        self.helper("smoke", '''#!/usr/bin/env bash
printf 'smoke %s\n' "$*" >> "$TRACE"
[[ "$SMOKE_VALID" == yes ]]
''')
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Workflow Fixture")
        (self.root / "Cargo.toml").write_text('[package]\nversion = "1.2.3"\n')
        self.git("add", "Cargo.toml")
        self.git("commit", "--quiet", "-m", "Default branch fixture")
        self.commit = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.commit)
        self.git("tag", "v1.2.3")
        self.git("switch", "--quiet", "-c", "side")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Other branch")
        self.other = self.git("rev-parse", "HEAD")
        self.git("tag", "v1.2.4")
        self.git("switch", "--quiet", "main")
        (self.root / "cosign.pub").write_text("monkeypatched fixture, not a key")
        archive = self.root / "tested-image/tested-image.tar"
        archive.parent.mkdir()
        archive.write_bytes(b"fixture archive, not a Docker image")
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        IMAGE_REPO="ghcr.io/fixture/service", IMAGE="ghcr.io/fixture/service:sha-" + self.commit,
                        GITHUB_REPOSITORY="fixture/service", GITHUB_REPOSITORY_OWNER="fixture",
                        GITHUB_WORKSPACE=str(self.root), GITHUB_SHA=self.commit, GITHUB_REF="refs/heads/main",
                        GITHUB_EVENT_NAME="push", DEFAULT_BRANCH="main", GITHUB_ACTOR="fixture",
                        GITHUB_OUTPUT=str(self.output), GITHUB_STEP_SUMMARY=str(self.summary),
                        GH_TOKEN="not-a-secret", TRACE=str(self.trace), RUNNER_TEMP=str(self.root),
                        RELEASE_TAG="", REQUIRE_CARGO_VERSION="false", COMMIT=self.commit,
                        DIGEST=DIGEST, EXPECTED_SHA256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                        EXPECTED_ID=IMAGE_ID, ACTUAL_ID=IMAGE_ID, ACTUAL_COMMIT=self.commit,
                        CURRENT_COMMIT=self.commit, LIVE_BRANCH="main", READBACK_DIGEST=DIGEST, PUBLIC_KEY="cosign.pub",
                        SMOKE_SCRIPT="bin/smoke", SMOKE_VALID="yes", SIGNATURE_VALID="yes")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True, timeout=5).strip()

    def helper(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def invoke(self, step, *, ok=True, **env):
        self.trace.write_text("")
        self.output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script(step)],
            cwd=self.root, env=self.env | env, text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return self.trace.read_text()

    def test_only_default_branch_or_its_versioned_history_can_build(self):
        step = "Require an approved source ref"
        self.invoke(step)
        self.assertIn(f"image=ghcr.io/fixture/service:sha-{self.commit}", self.output.read_text())
        self.invoke(step, ok=False, GITHUB_REF="refs/heads/side")
        self.invoke(step, ok=False, GITHUB_EVENT_NAME="pull_request")
        self.invoke(step, ok=False, IMAGE_REPO="ghcr.io/other/service")
        self.invoke(step, RELEASE_TAG="v1.2.3", GITHUB_EVENT_NAME="workflow_dispatch", REQUIRE_CARGO_VERSION="true")
        self.assertIn("image=ghcr.io/fixture/service:v1.2.3", self.output.read_text())
        self.invoke(step, RELEASE_TAG="v1.2.3", GITHUB_REF="refs/tags/v1.2.3")
        self.invoke(step, ok=False, RELEASE_TAG="latest", GITHUB_EVENT_NAME="workflow_dispatch")
        self.invoke(step, ok=False, RELEASE_TAG="v1.2.4", GITHUB_EVENT_NAME="workflow_dispatch", REQUIRE_CARGO_VERSION="true")
        self.git("switch", "--quiet", "side")
        self.invoke(step, ok=False, RELEASE_TAG="v1.2.4", GITHUB_REF="refs/tags/v1.2.4", GITHUB_SHA=self.other)

    def test_workflow_run_requires_successful_push_of_the_exact_commit(self):
        step = "Require an approved source ref"
        event = dict(GITHUB_EVENT_NAME="workflow_run", UPSTREAM_EVENT="push", UPSTREAM_BRANCH="main",
                     UPSTREAM_SHA=self.commit, UPSTREAM_RESULT="success")
        self.invoke(step, **event)
        for override in (dict(UPSTREAM_RESULT="failure"), dict(UPSTREAM_EVENT="pull_request"),
                         dict(UPSTREAM_SHA=self.other), dict(UPSTREAM_BRANCH="side")):
            self.invoke(step, ok=False, **(event | override))

    def test_save_rejects_an_image_replaced_by_smoke(self):
        self.invoke("Record the built image ID")
        self.assertEqual(self.output.read_text(), f"image_id={IMAGE_ID}\n")
        trace = self.invoke("Save the tested image", ok=False, ACTUAL_ID="sha256:" + "0" * 64)
        self.assertNotIn("docker save", trace)

    def test_archive_has_to_be_the_same_image_and_revision(self):
        step = "Verify the archive and loaded image"
        self.assertIn("docker load", self.invoke(step))
        self.assertNotIn("docker load", self.invoke(step, ok=False, EXPECTED_SHA256="0" * 64))
        self.invoke(step, ok=False, ACTUAL_ID="sha256:" + "0" * 64)
        self.invoke(step, ok=False, ACTUAL_COMMIT=self.other)

    def test_registry_gate_accepts_only_verified_smoked_digest(self):
        step = "Verify and smoke-test the exact registry digest"
        trace = self.invoke(step)
        self.assertLess(trace.index("cosign verify"), trace.index("docker pull"))
        self.assertLess(trace.index("docker pull"), trace.index("smoke"))
        self.assertEqual(self.output.read_text(), f"image={self.env['IMAGE']}\ndigest={DIGEST}\n")
        self.assertNotIn("docker pull", self.invoke(step, ok=False, SIGNATURE_VALID="no"))
        self.invoke(step, ok=False, SMOKE_VALID="no")
        self.assertEqual(self.output.read_text(), "")
        self.invoke(step, ok=False, ACTUAL_COMMIT=self.other)
        self.invoke(step, ok=False, PUBLIC_KEY="/dev/null")

    def test_latest_guard_and_digest_readback(self):
        step = "Promote only the verified current default branch digest"
        self.assertIn("imagetools create", self.invoke(step))
        trace = self.invoke(step, LIVE_BRANCH="release/stable")
        self.assertEqual(trace.count("git/ref/heads/release%2Fstable"), 2)
        self.assertIn("imagetools create", self.invoke(step, ok=False, POST_WRITE_COMMIT=self.other))
        self.assertNotIn("imagetools create", self.invoke(step, CURRENT_COMMIT=self.other))
        self.assertNotIn("imagetools create", self.invoke(step, ok=False, CURRENT_COMMIT="invalid"))
        self.invoke(step, ok=False, READBACK_DIGEST="sha256:" + "0" * 64)
