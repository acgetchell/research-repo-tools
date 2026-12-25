"""Real stable rustdoc checks for source and installed package consumers."""

import hashlib
import json
import os
import re
import shutil
import subprocess

import pytest

from research_repo_tools import cli
from research_repo_tools.cargo_docs import check_documentation
from research_repo_tools.process import run_command
from tests.doubles import raises, substitute, temporary_mapping
from tests.fixture_environment import rust_channel
from tests.fixtures import FIXTURES, snapshot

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

[lints.rust]
unexpected_cfgs = { level = "warn", check-cfg = ["cfg(consumer_doc, explicit_doc, docsrs)"] }
"""


class TestCargoDocumentation:
    @pytest.fixture(autouse=True)
    def prepare_cargo_documentation(self, cargo_project):
        self.root = cargo_project
        self.manifest = self.root / "Cargo.toml"
        self.manifest.write_bytes(MANIFEST)
        self.guide = self.root / "guide.md"
        self.guide.write_bytes(b"# Packaged documentation\n")
        (self.root / "src").mkdir()
        self.library = self.root / "src/lib.rs"
        shutil.copyfile(FIXTURES / "rust/cargo_docs.rs", self.library)
        (self.root / "rust-toolchain.toml").write_bytes(f'[toolchain]\nchannel = "{STABLE_RUST}"\n'.encode())
        run_command("rustup", ["run", STABLE_RUST, "cargo", "generate-lockfile", "--offline"], cwd=self.root, timeout=30)

    def test_public_cli_and_api_respect_feature_selection_and_keep_source_bytes(self, capsys):
        original = snapshot(self.root)
        default = check_documentation(self.root, "docs-fixture")
        assert f"release: {STABLE_RUST}" in default.compiler.splitlines()
        assert default.source_manifest_sha256 == hashlib.sha256(MANIFEST).hexdigest()
        assert default.source_lock_sha256 == hashlib.sha256(original["Cargo.lock"]).hexdigest()
        assert re.search(r"^[a-f0-9]{64}$", default.archive_sha256) is not None
        assert default.default_features
        explicit = check_documentation(self.root, "docs-fixture", features=("extra",), default_features=False)
        assert explicit.features == ("extra",)
        assert not explicit.default_features
        assert cli.main(["--root", str(self.root), "validation", "cargo-docs", "docs-fixture", "--all-features"]) == 0
        evidence = json.loads(capsys.readouterr().out)
        assert evidence["version"] == "0.1.0"
        assert evidence["all_features"]
        assert evidence["toolchain"] == STABLE_RUST
        assert snapshot(self.root) == original
        assert not (self.root / "target").exists()

    @pytest.mark.parametrize(
        ("variable", "value"), [("CARGO_BUILD_PROFILE", "release"), ("CARGO_PROFILE_DEV_TRIM_PATHS", "object"), ("CARGO_PROFILE_DEV_TRIM_PATHS", "all")]
    )
    def test_documentation_evidence_tracks_profile_overrides(self, monkeypatch, variable, value):
        before = check_documentation(self.root, "docs-fixture")
        monkeypatch.setenv(variable, value)
        after = check_documentation(self.root, "docs-fixture")
        assert before.configuration_sha256 != after.configuration_sha256

    @pytest.mark.parametrize("source", ["environment", "include"])
    def test_documentation_rejects_redirected_lock(self, monkeypatch, source):
        lock = self.root / "Cargo.lock"
        other = self.root / "alternate/Cargo.lock"
        other.parent.mkdir()
        original = lock.read_bytes()
        other.write_bytes(original + b"# alternate\n")
        if source == "environment":
            monkeypatch.setenv("CARGO_RESOLVER_LOCKFILE_PATH", str(other))
        else:
            config = self.root / ".cargo"
            config.mkdir()
            (config / "config.toml").write_bytes(b'include = ["resolver.toml"]\n')
            (config / "resolver.toml").write_bytes(b'[resolver]\nlockfile-path = "alternate/Cargo.lock"\n')
        with pytest.raises(ValueError, match="lockfile-path"):
            check_documentation(self.root, "docs-fixture")
        assert lock.read_bytes() == original and other.read_bytes() == original + b"# alternate\n"

    def test_documentation_evidence_tracks_included_profile(self):
        config = self.root / ".cargo"
        config.mkdir()
        (config / "config.toml").write_bytes(b'include = ["profiles.toml"]\n')
        profile = config / "profiles.toml"
        profile.write_bytes(b'build.profile = "dev"\n')
        before = check_documentation(self.root, "docs-fixture")
        profile.write_bytes(b'build.profile = "release"\n')
        after = check_documentation(self.root, "docs-fixture")
        assert before.configuration_sha256 != after.configuration_sha256

    def test_broken_optional_intra_doc_link_fails_the_stable_gate(self, capsys):
        self.library.write_bytes(self.library.read_bytes().replace(b"See [optional_api].", b"See [missing_optional_api]."))
        check_documentation(self.root, "docs-fixture")
        status = cli.main(["--root", str(self.root), "validation", "cargo-docs", "docs-fixture", "--all-features"])
        assert status == 1
        assert "unresolved link to `missing_optional_api`" in capsys.readouterr().err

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
        with temporary_mapping(os.environ, {"RUSTDOCFLAGS": "--check-cfg=cfg(consumer_doc,explicit_doc,docsrs)"}):
            # Environment flags take precedence over Cargo's build.rustdocflags.
            with pytest.raises(subprocess.CalledProcessError) as raised:
                check_documentation(self.root, "docs-fixture", cfg=("explicit_doc",))
            assert b"documentation settings missing" in raised.value.stderr
        evidence = check_documentation(self.root, "docs-fixture", cfg=("explicit_doc",))
        assert evidence.cfg == ("explicit_doc",)

    def test_unsupported_settings_fail_clearly_on_stable(self):
        with substitute("research_repo_tools.cargo_docs.run_command", raises(AssertionError("invalid settings reached Cargo"))):
            with pytest.raises(ValueError, match="array"):
                check_documentation(self.root, "docs-fixture", features="extra")  # ty: ignore[invalid-argument-type]  One feature is not a sequence of characters.
            with pytest.raises(ValueError, match="booleans"):
                check_documentation(self.root, "docs-fixture", all_features="false")  # ty: ignore[invalid-argument-type]  Exercise the runtime boundary.
        with pytest.raises(subprocess.CalledProcessError) as raised:
            check_documentation(self.root, "docs-fixture", cfg=("docsrs",))
        assert b"may not be used on the stable release channel" in raised.value.stderr
        with temporary_mapping(os.environ, {"RUSTC_BOOTSTRAP": "1"}):
            with pytest.raises(ValueError, match="requires RUSTC_BOOTSTRAP to be unset"):
                check_documentation(self.root, "docs-fixture")
        (self.root / ".cargo").mkdir(exist_ok=True)
        (self.root / ".cargo/config.toml").write_bytes(b'[env]\nRUSTC_BOOTSTRAP = { value = "1", force = true }\n')
        with pytest.raises(ValueError, match=r"requires RUSTC_BOOTSTRAP to be unset in .*config\.toml"):
            check_documentation(self.root, "docs-fixture")
