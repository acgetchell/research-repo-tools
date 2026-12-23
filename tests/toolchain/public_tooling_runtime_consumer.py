"""Deterministic source selection, availability and launch contracts."""

import ast
import contextlib
import http.client
import io
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.response
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from research_repo_tools import tooling_runtime as runtime
from research_repo_tools.changelog import template
from tests.doubles import Recorder, attribute, raises, returns, temporary_mapping

SHA = "a" * 40
VERSION = "9.8.7"
REPOSITORY = "example/tooling"


class Response(io.BytesIO):
    status = 200

    def __init__(self, url, data):
        super().__init__(data)
        self.url = url


class RedirectResponse(urllib.response.addinfourl):
    msg = "Found"


class TestToolingRuntime:
    @pytest.fixture(autouse=True)
    def prepare_tooling_runtime(self, resources):
        temporary = tempfile.TemporaryDirectory(prefix="tooling source café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manifest = self.root / "pyproject.toml"
        self.original = b'[project]\nname="unchanged-consumer"\nversion="1.0.0"\n'
        self.manifest.write_bytes(self.original)
        self.release: dict[str, Any] = {
            "info": {"name": runtime.PACKAGE, "version": VERSION, "requires_python": ">=3.15,<4"},
            "urls": [{"url": "https://files.pythonhosted.org/packages/fixture.whl", "size": 42, "yanked": False, "packagetype": "bdist_wheel"}],
        }
        self.responses = {
            f"https://pypi.org/pypi/{runtime.PACKAGE}/{VERSION}/json": json.dumps(self.release).encode(),
            f"https://api.github.com/repos/{REPOSITORY}/git/commits/{SHA}": json.dumps({"sha": SHA}).encode(),
            f"https://raw.githubusercontent.com/{REPOSITORY}/{SHA}/pyproject.toml": b'[project]\nname="research-repo-tools"\nversion="9.8.7"\nrequires-python=">=3.15"\n',
        }
        self.urls = []

        def open_request(request, **kwargs):
            assert kwargs == {"timeout": 30}
            url = request.full_url
            self.urls.append(url)
            if url not in self.responses:
                raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
            return Response(url, self.responses[url])

        self.http_open = runtime.urllib.request.OpenerDirector.open
        self.opener = resources.enter_context(attribute(runtime.urllib.request.OpenerDirector, "open", Recorder(open_request)))
        self.launch = resources.enter_context(attribute(runtime.subprocess, "run", Recorder(returns(subprocess.CompletedProcess([], 7)))))
        yield
        self.check_source_files()

    def check_source_files(self):
        assert self.manifest.read_bytes() == self.original
        assert list(self.root.iterdir()) == [self.manifest]

    def test_release_is_verified_before_launch_and_ambient_sources_cannot_replace_it(self):
        source = runtime.parse_source(release=VERSION)
        assert isinstance(source, runtime.ReleasePin)
        with temporary_mapping(os.environ, {"UV_FIND_LINKS": "unpublished", "UV_INDEX": "https://private.invalid", "UV_PROJECT": "elsewhere"}):
            assert runtime.run_tooling(source, ("release", "dependencies"), root=self.root, release_intent=True) == 7
        assert self.urls == [f"https://pypi.org/pypi/{runtime.PACKAGE}/{VERSION}/json"]
        arguments = self.launch.calls[-1].args[0]
        assert arguments[arguments.index("--from") + 1] == "research-repo-tools==9.8.7"
        assert arguments[-4:] == ["--root", str(self.root.resolve()), "release", "dependencies"]
        environment = self.launch.calls[-1].kwargs["env"]
        assert "UV_FIND_LINKS" not in environment
        assert "UV_INDEX" not in environment
        assert "UV_PROJECT" not in environment

    def test_existing_commit_selects_exact_git_requirement_and_declared_python(self):
        source = runtime.parse_source(github=REPOSITORY, commit=SHA)
        assert isinstance(source, runtime.GitHubPin)
        assert runtime.run_tooling(source, ("toolchain", "check"), root=self.root) == 7
        assert len(self.urls) == 2
        arguments = self.launch.calls[-1].args[0]
        assert arguments[arguments.index("--from") + 1] == f"research-repo-tools @ git+https://github.com/{REPOSITORY}.git@{SHA}"
        assert arguments[arguments.index("--python") + 1] == ">=3.15"

    def test_optional_extras_preserve_the_exact_source_selection(self, subtests):
        for source, requirement in (
            (runtime.ReleasePin(VERSION), f"research-repo-tools[python-tools]=={VERSION}"),
            (runtime.GitHubPin(REPOSITORY, SHA), f"research-repo-tools[python-tools] @ git+https://github.com/{REPOSITORY}.git@{SHA}"),
        ):
            with subtests.test(source=source):
                runtime.run_tooling(source, ("toolchain", "check"), root=self.root, extras=("python-tools",))
                arguments = self.launch.calls[-1].args[0]
                assert arguments[arguments.index("--from") + 1] == requirement

    def test_declared_runtime_follows_an_exact_source_transition(self, resources):
        policy = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="trusted source policy "))) / "dependency-sources.toml"
        header = 'schema=1\n[projects.python]\necosystem="python"\n[sources.tooling]\nproject="python"\npackage="research-repo-tools"\n'
        policy.write_bytes((header + f'github="{REPOSITORY}"\ncommit="{SHA}"\n').encode())
        selector = ["--source-policy", str(policy), "--selection", "tooling", "--root", str(self.root)]
        assert runtime.main([*selector, "--arguments-json", '["toolchain","check"]']) == 7
        command = self.launch.calls[-1].args[0]
        assert command[command.index("--from") + 1] == f"research-repo-tools @ git+https://github.com/{REPOSITORY}.git@{SHA}"
        self.launch.calls.clear()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            assert runtime.main([*selector, "--release-intent", "--arguments-json", '["release","dependencies"]']) == 1
        assert "exact published version" in errors.getvalue()
        assert not self.launch.calls
        policy.write_bytes((header + f'version="{VERSION}"\n').encode())
        release_args = ["release", "--isolated-runtime", "dependencies"]
        with temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "180"}):
            assert runtime.main([*selector, "--release-intent", "--arguments-json", json.dumps(release_args)]) == 7
        assert self.launch.calls[-1].kwargs["env"]["RRT_REGISTRY_TIMEOUT_SECONDS"] == "180"
        command = self.launch.calls[-1].args[0]
        assert command[command.index("--from") + 1 :] == [
            f"research-repo-tools=={VERSION}",
            "python",
            "-I",
            "-m",
            "research_repo_tools",
            "--root",
            str(self.root.resolve()),
            *release_args,
        ]

    def test_pinned_runtime_flags_reach_python_independently_of_option_order(self, subtests):
        for group_options in (
            ["--isolated-runtime", "--runtime-policy", "runtime.json"],
            ["--runtime-policy=runtime.json", "--isolated-runtime"],
        ):
            arguments = ["--config", "consumer.toml", "release", *group_options, "--runtime-policy-sha256", "a" * 64, "dependencies"]
            with subtests.test(group_options=group_options):
                assert runtime.run_tooling(runtime.ReleasePin(VERSION), tuple(arguments), root=self.root) == 7
                command = self.launch.calls[-1].args[0]
                assert command[command.index("python") :] == ["python", "-I", "-B", "-m", "research_repo_tools", "--root", str(self.root.resolve()), *arguments]

    def test_forwarded_arguments_cannot_select_the_bootstrap_interpreter(self):
        arguments = ("--config=release", "toolchain", "run", "example", "--", "release", "--isolated-runtime")
        runtime.run_tooling(runtime.ReleasePin(VERSION), arguments, root=self.root)
        command = self.launch.calls[-1].args[0]
        assert command[command.index("--from") + 2 :] == ["research-repo-tools", "--root", str(self.root.resolve()), *arguments]

    def test_named_tag_uses_the_isolated_bootstrap_interpreter(self):
        arguments = ("--config", "release.toml", "changelog", "tag", "v1.2.3", "--acceptance", "reviewed files/acceptance.json", "--isolated-runtime")
        runtime.run_tooling(runtime.ReleasePin(VERSION), arguments, root=self.root, release_intent=True)
        command = self.launch.calls[-1].args[0]
        assert command[command.index("--from") + 2 :] == ["python", "-I", "-m", "research_repo_tools", "--root", str(self.root.resolve()), *arguments]

    def test_timeout_diagnostic_omits_private_child_arguments(self):
        self.launch.action = raises(subprocess.TimeoutExpired(["uvx", "private-argument"], 7200))
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            assert runtime.main([VERSION, "--dry-run"]) == 1
        assert "7200 seconds" in errors.getvalue()
        assert "private-argument" not in errors.getvalue()

    def test_bootstrap_returns_shell_status_for_a_signalled_child(self):
        self.launch.action = returns(subprocess.CompletedProcess([], -15))
        assert runtime.main([VERSION, "--root", str(self.root), "--dry-run"]) == 143
        assert len(self.launch.calls) == 1

    def test_bootstrap_rejects_empty_root_before_resolving_or_applying(self, capsys):
        with pytest.raises(SystemExit) as raised:
            runtime.main([VERSION, "--root", "", "--apply"])
        assert raised.value.code == 2
        assert "--root requires a nonempty path" in capsys.readouterr().err
        assert self.urls == []
        assert not self.launch.calls

    def test_optional_github_credentials_are_sent_only_to_the_api(self, subtests):
        for lookup, primary, fallback, expected in (
            ("lookup-fixture", "primary-fixture", "fallback-fixture", "Bearer lookup-fixture"),
            ("", "primary-fixture", "fallback-fixture", "Bearer primary-fixture"),
            ("", "", "fallback-fixture", "Bearer fallback-fixture"),
            ("", "", "", None),
        ):
            with (
                subtests.test(lookup=lookup, primary=primary, fallback=fallback),
                temporary_mapping(os.environ, {"RRT_GITHUB_LOOKUP_TOKEN": lookup, "GITHUB_TOKEN": primary, "GH_TOKEN": fallback}),
            ):
                self.opener.calls.clear()
                for source in (runtime.GitHubPin(REPOSITORY, SHA), runtime.ReleasePin(VERSION)):
                    assert runtime.run_tooling(source, ("toolchain", "check"), root=self.root) == 7
                    environment = self.launch.calls[-1].kwargs["env"]
                    assert "RRT_GITHUB_LOOKUP_TOKEN" not in environment, "lookup-only credential reached the tooling environment"
                    assert environment["GITHUB_TOKEN"] == primary
                    assert environment["GH_TOKEN"] == fallback
                requests = [call.args[0] for call in self.opener.calls]
                assert len(requests) == 3
                assert requests[0].full_url == f"https://api.github.com/repos/{REPOSITORY}/git/commits/{SHA}"
                assert requests[0].get_header("Authorization") == expected
                assert requests[1].get_header("Authorization") is None
                assert requests[2].get_header("Authorization") is None

    def test_lookup_only_credentials_never_reach_legacy_offline_adoption(self, subtests):
        with tempfile.TemporaryDirectory() as temporary:
            metadata = Path(temporary) / "release.json"
            metadata.write_bytes(json.dumps(self.release).encode())
            for variable in ("RRT_GITHUB_LOOKUP_TOKEN", "rrt_github_lookup_token"):
                with subtests.test(variable=variable), temporary_mapping(os.environ, {variable: "lookup-fixture", "GH_TOKEN": "explicit-tooling-fixture"}):
                    assert runtime.main([VERSION, "--metadata-file", str(metadata), "--root", str(self.root), "--dry-run"]) == 7
                    environment = self.launch.calls[-1].kwargs["env"]
                    assert not any(key.upper() == "RRT_GITHUB_LOOKUP_TOKEN" for key in environment)
                    assert environment["GH_TOKEN"] == "explicit-tooling-fixture"
        assert not self.opener.calls

    def test_saved_metadata_obeys_the_same_byte_limit_as_the_registry(self, resources):
        metadata = Path(resources.enter_context(tempfile.TemporaryDirectory())) / "release.json"
        data = json.dumps(self.release).encode().ljust(1024 * 1024)
        metadata.write_bytes(data)
        args = [VERSION, "--metadata-file", str(metadata), "--root", str(self.root), "--dry-run"]
        assert runtime.main(args) == 7
        self.launch.calls.clear()
        metadata.write_bytes(data + b" ")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            assert runtime.main(args) == 1
        assert "byte limit" in errors.getvalue()
        assert not self.launch.calls
        assert not self.opener.calls

    def test_malformed_lookup_credentials_are_rejected_without_disclosing_them(self, subtests):
        for credential in ("fixture-secret\r\ninjected", "fixture-secret\x01", "fixture-secret café", " fixture-secret"):
            with (
                subtests.test(credential=repr(credential)),
                temporary_mapping(os.environ, {"RRT_GITHUB_LOOKUP_TOKEN": credential}),
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                assert runtime.main(["--github", REPOSITORY, "--commit", SHA, "--root", str(self.root), "--arguments-json", '["toolchain","check"]']) == 1
                assert "lookup credential" in errors.getvalue()
                assert "fixture-secret" not in errors.getvalue()
        assert not self.opener.calls
        assert not self.launch.calls

    def test_invalid_arguments_and_extras_fail_before_lookup(self, subtests):
        for arguments, extras in (((), ()), (("check\x00",), ()), (("check",), ("python-tools", "python-tools")), (("check",), ("x] @ bad",))):
            with subtests.test(arguments=arguments, extras=extras), pytest.raises(ValueError):
                runtime.run_tooling(runtime.ReleasePin(VERSION), arguments, root=self.root, extras=extras)
        assert not self.opener.calls
        assert not self.launch.calls

    def test_authenticated_redirect_is_rejected_before_contacting_a_second_host(self, subtests):
        headers = Message()
        headers["Location"] = "https://other.example.invalid/collect"
        url = f"https://api.github.com/repos/{REPOSITORY}/git/commits/{SHA}"
        for variable in ("GITHUB_TOKEN", "RRT_GITHUB_LOOKUP_TOKEN"):
            response = RedirectResponse(io.BytesIO(b""), headers, url, 302)
            credentials = {"GITHUB_TOKEN": "", "RRT_GITHUB_LOOKUP_TOKEN": ""} | {variable: "fixture-token"}
            with (
                subtests.test(variable=variable),
                temporary_mapping(os.environ, credentials),
                attribute(runtime.urllib.request.OpenerDirector, "open", self.http_open),
                attribute(runtime.urllib.request.HTTPSHandler, "https_open", Recorder(returns(response))) as transport,
                pytest.raises(ValueError, match="HTTP 302"),
            ):
                runtime.run_tooling(runtime.GitHubPin(REPOSITORY, SHA), ("toolchain", "check"), root=self.root)
            assert len(transport.calls) == 1
            request = transport.calls[-1].args[0]
            assert request.full_url == url
            assert request.get_header("Authorization") == "Bearer fixture-token"
            assert response.closed
        assert not self.launch.calls

    def test_nonexistent_version_and_commit_never_launch_or_fall_back(self, subtests):
        for source in (runtime.ReleasePin("9.8.8"), runtime.GitHubPin(REPOSITORY, "b" * 40)):
            with subtests.test(source=source), pytest.raises(ValueError, match="does not exist.*HTTP 404"):
                runtime.run_tooling(source, ("toolchain", "check"), root=self.root)
        assert len(self.urls) == 2
        assert not self.launch.calls

    def test_git_release_intent_fails_before_lookup(self):
        with pytest.raises(ValueError, match="development-only"):
            runtime.run_tooling(runtime.GitHubPin(REPOSITORY, SHA), ("release", "gate", "v1.0.0"), root=self.root, release_intent=True)
        assert not self.opener.calls
        assert not self.launch.calls

    def test_incomplete_floating_and_competing_sources_fail_at_parse(self, subtests):
        cases = (
            {},
            {"release": ">=9.8.7"},
            {"release": "latest"},
            {"release": ""},
            {"github": REPOSITORY},
            {"commit": SHA},
            {"release": VERSION, "github": REPOSITORY, "commit": SHA},
            {"github": REPOSITORY, "commit": "main"},
            {"github": REPOSITORY, "commit": SHA[:7]},
            {"github": REPOSITORY, "commit": SHA.upper()},
            {"github": "https://github.com/" + REPOSITORY, "commit": SHA},
        )
        for values in cases:
            with subtests.test(values=values), pytest.raises(ValueError):
                runtime.parse_source(**values)
        assert not self.opener.calls
        assert not self.launch.calls

    def test_missing_yanked_and_malformed_releases_never_launch(self, subtests):
        url = f"https://pypi.org/pypi/{runtime.PACKAGE}/{VERSION}/json"
        for document in (
            {},
            {"info": self.release["info"], "urls": []},
            {"info": self.release["info"], "urls": [{**self.release["urls"][0], "yanked": True}]},
            {"info": {**self.release["info"], "version": "9.8.6"}, "urls": self.release["urls"]},
            {"info": {**self.release["info"], "requires_python": "--python evil"}, "urls": self.release["urls"]},
            {"info": self.release["info"], "urls": [{**self.release["urls"][0], "size": True}]},
        ):
            self.responses[url] = json.dumps(document).encode()
            with subtests.test(document=document), pytest.raises(ValueError):
                runtime.run_tooling(runtime.ReleasePin(VERSION), ("toolchain", "check"), root=self.root)
        self.responses[url] = json.dumps(self.release).removesuffix("}").encode() + b',"extra":1e9999}'
        with pytest.raises(ValueError, match="non-finite"):
            runtime.run_tooling(runtime.ReleasePin(VERSION), ("toolchain", "check"), root=self.root)
        assert not self.launch.calls

    def test_unverified_or_wrong_project_commit_never_launches(self, subtests):
        commit_url = f"https://api.github.com/repos/{REPOSITORY}/git/commits/{SHA}"
        manifest_url = f"https://raw.githubusercontent.com/{REPOSITORY}/{SHA}/pyproject.toml"
        for url, data in (
            (commit_url, b'{"sha":"wrong"}'),
            (commit_url, b'{"sha":"a","sha":"b"}'),
            (manifest_url, b'[project]\nname="different-package"\n'),
            (manifest_url, b"malformed TOML"),
        ):
            original = self.responses[url]
            self.responses[url] = data
            with subtests.test(url=url, data=data), pytest.raises(ValueError):
                runtime.run_tooling(runtime.GitHubPin(REPOSITORY, SHA), ("toolchain", "check"), root=self.root)
            self.responses[url] = original
        assert not self.launch.calls

    def test_unavailable_lookup_never_launches(self):
        with attribute(runtime.urllib.request.OpenerDirector, "open", raises(urllib.error.URLError("offline"))):
            with pytest.raises(ValueError, match="lookup failed"):
                runtime.run_tooling(runtime.ReleasePin(VERSION), ("toolchain", "check"), root=self.root)
        assert not self.launch.calls

    def test_parseable_short_read_never_launches(self, monkeypatch):
        # A bounded HTTPResponse.read can return bytes with a positive Content-Length remaining.
        monkeypatch.setattr(Response, "length", 42, raising=False)
        with pytest.raises(ValueError, match="lookup failed"):
            runtime.run_tooling(runtime.ReleasePin(VERSION), ("toolchain", "check"), root=self.root)
        assert not self.launch.calls

    def test_truncated_lookup_is_a_clean_cli_failure_without_launch(self):
        with attribute(Response, "read", raises(http.client.IncompleteRead(b"partial", 42))), contextlib.redirect_stderr(io.StringIO()) as errors:
            assert runtime.main(["--version", VERSION, "--root", str(self.root), "--arguments-json", '["toolchain","check"]']) == 1
        assert "lookup failed" in errors.getvalue()
        assert "Traceback" not in errors.getvalue()
        assert not self.launch.calls

    def test_cli_json_arguments_are_literal_and_missing_sources_are_clean_errors(self):
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            assert runtime.main(["--version", "9.8.8", "--root", str(self.root), "--arguments-json", '["toolchain","check"]']) == 1
        assert "does not exist" in errors.getvalue()
        assert "Traceback" not in errors.getvalue()
        assert not self.launch.calls
        literal = "$(touch should-not-exist); 'quoted'"
        assert runtime.main(["--version", VERSION, "--root", str(self.root), "--arguments-json", json.dumps(["toolchain", "run", "--", "echo", literal])]) == 7
        assert self.launch.calls[-1].args[0][-1] == literal

    def test_reviewed_adoption_id_reaches_the_target_package(self):
        plan = "f" * 64
        assert runtime.main([VERSION, "--root", str(self.root), "--apply-plan", plan]) == 7
        assert self.launch.calls[-1].args[0][-4:] == ["toolchain", "adopt", "--apply-plan", plan]

    def test_packaged_bootstrap_is_the_single_implementation_with_old_python_syntax(self):
        exported = template("python-bootstrap.py")
        assert exported == Path(runtime.__file__).read_text(encoding="utf-8")
        ast.parse(exported, feature_version=(3, 8))
