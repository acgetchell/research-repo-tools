"""Exercise installed Python and Cargo registry publication workflows."""

import os
import tempfile
from pathlib import Path

from tests.doubles import temporary_mapping
from tests.releases.public_workflow_consumer import MaintainerWorkflowCase


class TestRegistryWorkflows(MaintainerWorkflowCase):
    def test_python_release_stages_reviews_dispatches_resumes_and_verifies(self, resources, subtests):
        with tempfile.TemporaryDirectory(prefix="python release café ") as directory:
            self.exercise(resources, subtests, Path(directory).resolve(), cargo=False)

    def test_large_signed_native_selection_leaves_the_reviewed_release_in_draft(self, resources, subtests):
        with tempfile.TemporaryDirectory(prefix="dispatch capacity café ") as directory:
            self.exercise(resources, subtests, Path(directory).resolve(), cargo=False, oversized_dispatch=True)

    def test_cargo_release_stages_reviews_dispatches_resumes_and_verifies(self, resources, subtests):
        with tempfile.TemporaryDirectory(prefix="cargo release café ") as directory:
            work = Path(directory).resolve()
            external = work / "ambient project"
            settings = {
                "UV_DEFAULT_INDEX": "https://mirror.invalid/simple",
                "UV_INDEX": "https://extra.invalid/simple",
                "UV_PROJECT": str(external),
                "UV_PROJECT_ENVIRONMENT": str(external / ".venv"),
                "RUSTC_WRAPPER": str(external / "missing-wrapper"),
            }
            resources.enter_context(temporary_mapping(os.environ, settings))
            self.exercise(resources, subtests, work, cargo=True)
            assert not external.exists()

    def test_nested_cargo_release_uses_its_manifest_and_the_root_changelog(self, resources, subtests):
        with tempfile.TemporaryDirectory(prefix="nested release café ") as directory:
            self.exercise(resources, subtests, Path(directory).resolve(), cargo=True, crate_path="crate", publisher_only_retry=True)
