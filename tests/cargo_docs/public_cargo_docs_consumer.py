"""Real stable rustdoc checks for source and installed package consumers."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from research_repo_tools import cli
from research_repo_tools.cargo_docs import check_documentation
from research_repo_tools.process import run_command
from tests.doubles import raises, substitute, temporary_mapping
from tests.fixture_environment import cargo_environment, rust_channel

STABLE_RUST = rust_channel()
MANIFEST = b"""[package]
name = "docs-fixture"
version = "0.1.0"
edition = "2024"
include = ["src/**", "Cargo.toml", "guide.md"]

[features]
default = ["default-api"]
default-api = []
extra = []
"""
LIBRARY = b"""#![doc = include_str!("../guide.md")]
#![cfg_attr(feature = "default-api", doc = "See [default_api].")]
#![cfg_attr(feature = "extra", doc = "See [optional_api].")]

#[cfg(feature = "default-api")]
pub fn default_api() {}
#[cfg(feature = "extra")]
pub fn optional_api() {}
"""


class TestCargoDocumentation:
    @pytest.fixture(autouse=True)
    def prepare_cargo_documentation(self, resources):
        directory = tempfile.TemporaryDirectory(prefix="stable cargo docs café ")
        resources.callback(directory.cleanup)
        area = Path(directory.name).resolve()
        self.root = area / "consumer"
        self.root.mkdir()
        resources.enter_context(temporary_mapping(os.environ, cargo_environment(area / "cargo-home"), clear=True))
        self.manifest = self.root / "Cargo.toml"
        self.manifest.write_bytes(MANIFEST)
        self.guide = self.root / "guide.md"
        self.guide.write_bytes(b"# Packaged documentation\n")
        (self.root / "src").mkdir()
        self.library = self.root / "src/lib.rs"
        self.library.write_bytes(LIBRARY)
        (self.root / "rust-toolchain.toml").write_bytes(f'[toolchain]\nchannel = "{STABLE_RUST}"\n'.encode())
        run_command("rustup", ["run", STABLE_RUST, "cargo", "generate-lockfile", "--offline"], cwd=self.root, timeout=30)

    def test_public_cli_and_api_respect_feature_selection_and_keep_source_bytes(self):
        original = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        default = check_documentation(self.root, "docs-fixture")
        assert f"release: {STABLE_RUST}" in default.compiler.splitlines()
        assert default.source_manifest_sha256 == hashlib.sha256(MANIFEST).hexdigest()
        assert default.source_lock_sha256 == hashlib.sha256(original[self.root / "Cargo.lock"]).hexdigest()
        assert re.search(r"^[a-f0-9]{64}$", default.archive_sha256) is not None
        assert default.default_features
        explicit = check_documentation(self.root, "docs-fixture", features=("extra",), default_features=False)
        assert explicit.features == ("extra",)
        assert not explicit.default_features
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert cli.main(["--root", str(self.root), "validation", "cargo-docs", "docs-fixture", "--all-features"]) == 0
        evidence = json.loads(output.getvalue())
        assert evidence["version"] == "0.1.0"
        assert evidence["all_features"]
        assert evidence["toolchain"] == STABLE_RUST
        assert {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()} == original
        assert not (self.root / "target").exists()

    def test_broken_optional_intra_doc_link_fails_the_stable_gate(self):
        self.library.write_bytes(LIBRARY.replace(b"See [optional_api].", b"See [missing_optional_api]."))
        check_documentation(self.root, "docs-fixture")
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            status = cli.main(["--root", str(self.root), "validation", "cargo-docs", "docs-fixture", "--all-features"])
        assert status == 1
        assert "unresolved link to `missing_optional_api`" in error.getvalue()

    def test_missing_packaged_doc_input_fails_despite_existing_source_file(self):
        self.manifest.write_bytes(MANIFEST.replace(b', "guide.md"', b""))
        with pytest.raises(subprocess.CalledProcessError) as raised:
            check_documentation(self.root, "docs-fixture")
        assert b"couldn't read" in raised.value.stderr
        assert b"guide.md" in raised.value.stderr
        assert self.guide.read_bytes() == b"# Packaged documentation\n"

    def test_consumer_config_and_explicit_cfg_reach_packaged_rustdoc(self):
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_bytes(b'[build]\nrustdocflags = ["--cfg", "consumer_doc"]\n')
        self.library.write_bytes(
            LIBRARY + b'\n#[cfg(doc)]\n#[cfg(not(all(consumer_doc, explicit_doc)))]\ncompile_error!("documentation settings missing");\n'
            b'\n#[cfg(doc)]\n#[cfg(docsrs)]\ncompile_error!("docsrs cfg was enabled automatically");\n'
        )
        # Cargo config, and not any caller's Rust flags, should supply consumer_doc.
        with temporary_mapping(os.environ, {"RUSTDOCFLAGS": "--check-cfg=cfg(consumer_doc,explicit_doc,docsrs)"}):
            # Environment flags take precedence over Cargo's build.rustdocflags.
            with pytest.raises(subprocess.CalledProcessError) as raised:
                check_documentation(self.root, "docs-fixture", cfg=("explicit_doc",))
            assert b"documentation settings missing" in raised.value.stderr
        (self.root / ".cargo/config.toml").write_bytes(
            b'[build]\nrustdocflags = ["--cfg", "consumer_doc", "--check-cfg=cfg(consumer_doc,explicit_doc,docsrs)"]\n'
        )
        evidence = check_documentation(self.root, "docs-fixture", cfg=("explicit_doc",))
        assert evidence.cfg == ("explicit_doc",)

    def test_unsupported_settings_fail_clearly_on_stable(self):
        with substitute("research_repo_tools.cargo_docs.run_command", raises(AssertionError("invalid settings reached Cargo"))):
            with pytest.raises(ValueError, match="array"):
                check_documentation(self.root, "docs-fixture", features="extra")  # ty: ignore[invalid-argument-type]  One feature is not a sequence of characters.
            with pytest.raises(ValueError, match="booleans"):
                check_documentation(self.root, "docs-fixture", all_features="false")  # ty: ignore[invalid-argument-type]  Exercise the runtime boundary.
        self.library.write_bytes(b"#![cfg_attr(docsrs, feature(doc_cfg))]\n" + LIBRARY)
        with pytest.raises(subprocess.CalledProcessError) as raised:
            check_documentation(self.root, "docs-fixture", cfg=("docsrs",))
        assert b"may not be used on the stable release channel" in raised.value.stderr
        with temporary_mapping(os.environ, {"RUSTC_BOOTSTRAP": "1"}):
            with pytest.raises(ValueError, match="requires RUSTC_BOOTSTRAP to be unset"):
                check_documentation(self.root, "docs-fixture")
