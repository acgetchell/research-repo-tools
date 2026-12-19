"""Installed SARIF selection, metadata, indexing and failure contracts."""

import copy
import io
import json
import os
import re
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from research_repo_tools import config, sarif
from research_repo_tools.cli import main
from tests.doubles import attribute, returns, substitute
from tests.fixtures import snapshot


def document():
    return {
        "version": "2.1.0",
        "properties": {"source": "synthetic"},
        "runs": [
            {
                "tool": {"driver": {"name": "Scanner", "rules": [{"id": "foreign.rule"}, {"id": "project.rule", "properties": {"credit": "author"}}]}},
                "results": [
                    {"ruleId": "foreign.rule", "ruleIndex": 0, "message": {"text": "foreign"}},
                    {"ruleId": "project.rule", "ruleIndex": 1, "rule": {"id": "project.rule", "index": 1}, "message": {"text": "selected"}},
                ],
                "automationDetails": {"guid": "12345678-1234-1234-1234-123456789abc"},
                "invocations": [{"executionSuccessful": True}],
                "originalUriBaseIds": {"SRCROOT": {"uri": "file:///repo/"}},
                "properties": {"ruleIndex": 99},
            }
        ],
    }


class TestSarifConsumer:
    @pytest.mark.parametrize("destination", [".", "..", ".git", ".git/refs", "../../policy", "../CONSUMER", "../other-checkout"])
    def test_split_preserves_checkout_and_configuration_with_external_input(self, tmp_path, destination, capsys):
        root = tmp_path / "work" / "consumer"
        root.mkdir(parents=True)
        (root / "keep").write_bytes(b"checkout")
        ref = root / ".git/refs/heads/main"
        ref.parent.mkdir(parents=True)
        ref.write_bytes(b"retained revision\n")
        other = root.parent / "other-checkout"
        other.mkdir()
        (other / ".git").write_bytes(b"gitdir: ../fixture-metadata\n")
        source = tmp_path / "input.sarif"
        source.write_bytes(b'{"version":"2.1.0","runs":[]}')
        policy = tmp_path / "policy" / "settings.toml"
        policy.parent.mkdir()
        original = b'[sarif.drivers]\nScanner=["project."]\n'
        policy.write_bytes(original)
        before = snapshot(tmp_path)

        assert main(["--config", str(policy), "--root", str(root), "sarif", "split", str(source), "--output", destination]) == 1
        streams = capsys.readouterr()
        error = (
            "must not replace a checkout or Git metadata"
            if destination in {".git", ".git/refs", "../other-checkout"}
            else "must not contain the consumer root or a configuration input"
        )
        assert streams.out == "" and error in streams.err
        assert snapshot(tmp_path) == before

    def test_split_protects_separate_worktree_and_common_git_directories(self, tmp_path, subtests, capsys):
        root = tmp_path / "consumer"
        root.mkdir()
        metadata = tmp_path / "storage" / "worktree"
        metadata.mkdir(parents=True)
        common = tmp_path / "shared"
        common.mkdir()
        (root / ".git").write_bytes(b"gitdir: ../storage/worktree\n")
        (metadata / "commondir").write_bytes(b"../../shared\n")
        policy = root / "settings.toml"
        policy.write_bytes(b'[sarif.drivers]\nScanner=["project."]\n')
        (root / "input.sarif").write_bytes(b'{"version":"2.1.0","runs":[]}')
        args = ["--config", str(policy), "sarif", "split", "input.sarif"]
        before = snapshot(tmp_path)
        for destination in (metadata, metadata.parent, metadata / "logs", common / "refs"):
            with subtests.test(output=destination):
                assert main([*args, "--output", str(destination)]) == 1
                assert "Git metadata" in capsys.readouterr().err
                assert snapshot(tmp_path) == before
        assert main([*args, "--output", "reports", "--github-output", str(common / "output")]) == 1
        assert "Git metadata" in capsys.readouterr().err
        assert snapshot(tmp_path) == before

    @pytest.mark.parametrize("hardlink", [False, True], ids=["direct", "hardlink"])
    def test_split_preserves_configuration_used_as_command_file(self, tmp_path, capsys, hardlink):
        policy = tmp_path / "settings.toml"
        original = b'[sarif.drivers]\nScanner=["project."]\n'
        policy.write_bytes(original)
        (tmp_path / "input.sarif").write_bytes(b'{"version":"2.1.0","runs":[]}')
        sidecar = policy
        if hardlink:
            sidecar = tmp_path / "github-output"
            sidecar.hardlink_to(policy)
        args = ["--config", str(policy), "sarif", "split", "input.sarif", "--output", "reports", "--github-output", sidecar.name]
        assert main(args) == 1
        streams = capsys.readouterr()
        assert streams.out == "" and "sidecar must not overwrite a configuration input" in streams.err
        assert sidecar.samefile(policy)
        assert policy.read_bytes() == original
        assert not (tmp_path / "reports").exists()

    def test_source_link_stored_inside_output_is_rejected(self, subtests):
        for directory_link in (False, True):
            with subtests.test(directory_link=directory_link), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                output, external = root / "reports", root / "external"
                output.mkdir()
                external.mkdir()
                source = external / "input.sarif"
                original = b'{"version":"2.1.0","runs":[]}\r\n'
                source.write_bytes(original)
                (output / "old.sarif").write_bytes(b"previous\r\n")
                alias = output / "alias"
                try:
                    alias.symlink_to(external if directory_link else source, target_is_directory=directory_link)
                except OSError as error:
                    if getattr(error, "winerror", None) == 1314:
                        pytest.skip("symlinks are unavailable")
                    raise
                selected = alias / source.name if directory_link else alias
                assert selected.resolve() == source
                with pytest.raises(ValueError, match="source must be outside"):
                    sarif.split(selected, output, sarif.SarifPolicy({"Scanner": ()}))
                assert alias.is_symlink()
                assert selected.read_bytes() == original
                assert (output / "old.sarif").read_bytes() == b"previous\r\n"
                assert sorted(path.name for path in output.iterdir()) == ["alias", "old.sarif"]

    def test_portable_case_alias_of_source_parent_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            output = root / "reports"
            output.mkdir()
            source = output / "input.sarif"
            original = b'{"version":"2.1.0","runs":[]}\r\n'
            source.write_bytes(original)
            with pytest.raises(ValueError, match="source must be outside"):
                sarif.split(source, root / "REPORTS", sarif.SarifPolicy({"Scanner": ()}))
            assert source.read_bytes() == original
            assert [path.name for path in root.iterdir()] == ["reports"]

    def test_source_alias_into_output_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            output = root / "reports"
            output.mkdir()
            source = output / "input.sarif"
            original = b'{"version":"2.1.0","runs":[]}\r\n'
            source.write_bytes(original)
            alias = root / "alias.sarif"
            try:
                alias.symlink_to(source)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    pytest.skip("file symlinks are unavailable")
                raise
            assert alias.resolve() == source
            with pytest.raises(ValueError, match="source must be outside"):
                sarif.split(alias, output, sarif.SarifPolicy({"Scanner": ()}))
            assert source.read_bytes() == original
            assert alias.is_symlink()

    def test_input_inside_output_is_rejected_without_replacing_any_bytes(self, subtests):
        for value in (document(), {"version": "2.1.0", "runs": []}):
            for nested in (False, True):
                with subtests.test(value=value, nested=nested), tempfile.TemporaryDirectory() as directory:
                    output = Path(directory).resolve() / "reports"
                    source = output / "nested" / "input.sarif" if nested else output / "input.sarif"
                    source.parent.mkdir(parents=True)
                    source.write_bytes(json.dumps(value).encode())
                    (output / "old.sarif").write_bytes(b"previous\r\n")
                    before = snapshot(output)
                    with pytest.raises(ValueError, match="source must be outside"):
                        sarif.split(source, output, sarif.SarifPolicy({"Scanner": ()}))
                    assert before == snapshot(output)

    def test_publication_status_survives_a_strict_legacy_terminal_encoding(self):
        with tempfile.TemporaryDirectory(prefix="sarif 漢字 ") as directory:
            root = Path(directory).resolve()
            (root / "input.sarif").write_bytes(json.dumps(document()).encode())
            settings = config.parse({"sarif": {"drivers": {"Scanner": ["project."]}}}, root=root)
            buffer = io.BytesIO()
            with io.TextIOWrapper(buffer, encoding="cp1252", errors="strict", newline="\n") as output:
                with substitute("research_repo_tools.cli.config.load", returns(settings)), redirect_stdout(output):
                    assert main(["sarif", "split", "input.sarif", "--output", "reports"]) == 0
                output.flush()
                assert b"\\u6f22\\u5b57" in buffer.getvalue()
            assert len(list((root / "reports").glob("*.sarif"))) == 1

    def test_namespace_filter_reindexes_both_reference_forms_and_preserves_metadata(self):
        source = document()
        original = copy.deepcopy(source)
        (output,) = sarif.transform(source, sarif.SarifPolicy({"Scanner": ("project.",)}, "review"))
        result = json.loads(output.payload)
        run = result["runs"][0]
        assert [rule["id"] for rule in run["tool"]["driver"]["rules"]] == ["project.rule"]
        assert run["results"][0]["ruleIndex"] == 0
        assert run["results"][0]["rule"]["index"] == 0
        assert run["properties"] == {"ruleIndex": 99}
        assert run["originalUriBaseIds"] == original["runs"][0]["originalUriBaseIds"]
        assert run["automationDetails"]["guid"] == original["runs"][0]["automationDetails"]["guid"]
        # GitHub splits at the last slash into category and optional run ID.
        assert run["automationDetails"]["id"].rpartition("/") == (output.category, "/", "")
        assert output.filename == f"{output.category}.sarif"
        assert result["properties"] == original["properties"]
        assert source == original

    def test_empty_runs_repeated_names_and_slug_collisions_have_stable_distinct_categories(self):
        run = document()["runs"][0]
        empty: dict[str, Any] = {"tool": {"driver": {"name": "Scanner"}}}
        collision = copy.deepcopy(run)
        collision["tool"]["driver"]["name"] = "SCANNER"
        source = {"version": "2.1.0", "runs": [empty, run, run, collision]}
        policy = sarif.SarifPolicy({"Scanner": (), "SCANNER": ()})
        outputs = sarif.transform(source, policy)
        assert len({item.filename for item in outputs}) == 3
        categories = [json.loads(item.payload)["runs"][0]["automationDetails"]["id"].rpartition("/")[0] for item in outputs]
        assert categories == [item.category for item in outputs]
        assert len(set(categories)) == 3
        assert outputs[0].category.endswith("-2")
        empty.update(tool={"driver": {"name": "Scanner", "rules": [{"id": "project.empty"}]}})
        assert [item.category for item in sarif.transform(source, policy)[1:]] == [item.category for item in outputs]

    def test_descriptor_relationships_notifications_and_overrides_are_reindexed(self):
        source = document()
        run = source["runs"][0]
        run["tool"]["driver"]["rules"][1]["relationships"] = [{"target": {"id": "project.rule", "index": 1}, "kinds": ["superset"]}]
        run["invocations"][0]["toolExecutionNotifications"] = [{"associatedRule": {"id": "project.rule", "index": 1}, "message": {"text": "note"}}]
        run["invocations"][0]["ruleConfigurationOverrides"] = [{"descriptor": {"id": "project.rule", "index": 1}, "configuration": {"level": "warning"}}]
        (output,) = sarif.transform(source, sarif.SarifPolicy({"Scanner": ("project.",)}))
        transformed = json.loads(output.payload)["runs"][0]
        assert transformed["tool"]["driver"]["rules"][0]["relationships"][0]["target"]["index"] == 0
        assert transformed["invocations"][0]["toolExecutionNotifications"][0]["associatedRule"]["index"] == 0
        assert transformed["invocations"][0]["ruleConfigurationOverrides"][0]["descriptor"]["index"] == 0

    def test_invalid_metadata_references_preserve_previous_publication_even_in_unselected_runs(self, subtests):
        for kind in ("relationship", "notification", "override"):
            for reference, diagnostic in (
                ({"id": "foreign.rule", "index": 1}, "inconsistent rule identity"),
                ({"id": "", "index": 1}, "nonempty string"),
                ({"id": 12}, "nonempty string"),
                ({"index": 99}, "removed or invalid rule index"),
                ({"id": "project.rule", "toolComponent": {"index": 0}}, "extension rule references"),
            ):
                for selected in ("Scanner", "unselected"):
                    with subtests.test(kind=kind, reference=reference, selected=selected), tempfile.TemporaryDirectory() as directory:
                        root = Path(directory).resolve()
                        source, output = root / "input.sarif", root / "reports"
                        output.mkdir()
                        (output / "old.sarif").write_bytes(b"previous\r\n")
                        value = document()
                        run = value["runs"][0]
                        if kind == "relationship":
                            run["tool"]["driver"]["rules"][1]["relationships"] = [{"target": reference}]
                        elif kind == "notification":
                            run["invocations"][0]["toolExecutionNotifications"] = [{"associatedRule": reference, "message": {"text": "note"}}]
                        else:
                            run["invocations"][0]["ruleConfigurationOverrides"] = [{"descriptor": reference, "configuration": {"level": "warning"}}]
                        source.write_bytes(json.dumps(value).encode())
                        with pytest.raises(ValueError, match=diagnostic):
                            sarif.split(source, output, sarif.SarifPolicy({selected: ("project.",)}))
                        assert {path.name for path in output.iterdir()} == {"old.sarif"}
                        assert (output / "old.sarif").read_bytes() == b"previous\r\n"

    def test_metadata_referencing_a_removed_rule_rejects_selection(self):
        value = document()
        value["runs"][0]["invocations"][0]["ruleConfigurationOverrides"] = [
            {"descriptor": {"id": "foreign.rule", "index": 0}, "configuration": {"level": "warning"}}
        ]
        with pytest.raises(ValueError, match="removed or invalid"):
            sarif.transform(value, sarif.SarifPolicy({"Scanner": ("project.",)}))

    def test_validation_precedes_publication_and_empty_generation_removes_stale_members(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, output = root / "input.sarif", root / "reports"
            output.mkdir()
            (output / "previous.sarif").write_bytes(b"old\r\n")
            policy = sarif.SarifPolicy({"Scanner": ()})
            for payload in (b'{"version":"2.1.0","runs":[],"bad":NaN}', b'{"version":"2.1.0","runs":[],"runs":[]}'):
                source.write_bytes(payload)
                with pytest.raises(ValueError):
                    sarif.split(source, output, policy)
                assert (output / "previous.sarif").read_bytes() == b"old\r\n"
            source.write_bytes(b'{"version":"2.1.0","runs":[]}')
            assert sarif.split(source, output, policy) == ()
            assert list(output.iterdir()) == []

    def test_invalid_structure_and_indices_are_rejected_even_for_unselected_drivers(self, subtests):
        for change in ("version", "driver", "results", "rules", "index", "identity", "extension", "finite", "invocation"):
            with subtests.test(change=change):
                source = document()
                run = source["runs"][0]
                if change == "version":
                    source["version"] = "2.0.0"
                if change == "driver":
                    run["tool"]["driver"]["name"] = ""
                if change == "results":
                    run["results"] = [1]
                if change == "rules":
                    run["tool"]["driver"]["rules"] = [{"id": "same"}, {"id": "same"}]
                if change == "index":
                    run["results"][0]["ruleIndex"] = True
                if change == "identity":
                    run["results"][0]["ruleId"] = "mismatch"
                if change == "extension":
                    run["results"][0]["rule"] = {"id": "foreign.rule", "toolComponent": {"index": 0}}
                if change == "finite":
                    run["properties"] = {"number": float("inf")}
                if change == "invocation":
                    run["invocations"] = [{"executionSuccessful": False}]
                with pytest.raises(ValueError):
                    sarif.transform(source, sarif.SarifPolicy({"other": ()}))

    def test_cli_uses_explicit_consumer_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "input.sarif").write_bytes(json.dumps(document()).encode())
            (root / "pyproject.toml").write_bytes(
                b'[tool.research-repo-tools.sarif]\ncategory-prefix="review"\n[tool.research-repo-tools.sarif.drivers]\nScanner=["project."]\n'
            )
            assert main(["--root", str(root), "sarif", "split", "input.sarif", "--github-output", "outputs", "--output", "reports"]) == 0
            assert (root / "outputs").read_bytes() == f"SARIF_DIRECTORY={root / 'reports'}\nSARIF_HAS_UPLOADABLE_RUNS=true\nSARIF_RUN_COUNT=1\n".encode()
            assert len(list((root / "reports").glob("*.sarif"))) == 1
            with substitute("research_repo_tools.cli.config.load", returns(config.parse({}, root=root))):
                assert main(["sarif", "split", "input.sarif", "--output", "reports"]) == 1

    @pytest.mark.parametrize("failure", ["missing-parent", "denied-parent", "denied-file"])
    def test_command_file_preflight_preserves_previous_reports(self, tmp_path, capsys, monkeypatch, failure):
        (tmp_path / "pyproject.toml").write_bytes(b'[tool.research-repo-tools.sarif.drivers]\nScanner=["project."]\n')
        (tmp_path / "input.sarif").write_bytes(json.dumps(document()).encode())
        destination = tmp_path / "reports"
        destination.mkdir()
        (destination / "old.sarif").write_bytes(b"previous generation")
        command_file = tmp_path.resolve() / "sidecar/outputs"
        if failure != "missing-parent":
            command_file.parent.mkdir()
        if failure == "denied-parent":
            access = os.access
            monkeypatch.setattr(os, "access", lambda path, mode: path != command_file.parent and access(path, mode))
        elif failure == "denied-file":
            command_file.write_bytes(b"prior=value\n")
            original = Path.open

            def deny_write(path, mode="r", *args, **kwargs):
                if path == command_file and "+" in mode:
                    raise PermissionError(f"access denied to {command_file}")
                return original(path, mode, *args, **kwargs)

            monkeypatch.setattr(Path, "open", deny_write)
        before = snapshot(tmp_path)
        assert main(["--root", str(tmp_path), "sarif", "split", "input.sarif", "--output", "reports", "--github-output", str(command_file)]) == 1
        streams = capsys.readouterr()
        assert streams.out == "" and command_file.name in streams.err
        assert snapshot(tmp_path) == before

    def test_cli_command_file_hardlinks_to_outputs_fail_before_publishing(self, subtests):
        for member in ("old.sarif", "nested/old.sarif"):
            with subtests.test(member=member), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source = root / "input.sarif"
                original = json.dumps(document()).encode()
                source.write_bytes(original)
                destination = root / "reports"
                previous = destination / member
                previous.parent.mkdir(parents=True)
                previous.write_bytes(b"old generation")
                command_file, retained = root / "command-file", root / "retained.sarif"
                command_file.hardlink_to(previous)
                retained.hardlink_to(previous)
                assert command_file.samefile(previous)
                assert retained.samefile(previous)
                settings = config.parse({"sarif": {"drivers": {"Scanner": ["project."]}}}, root=root)
                errors, output = io.StringIO(), io.StringIO()
                with substitute("research_repo_tools.cli.config.load", returns(settings)), redirect_stdout(output), redirect_stderr(errors):
                    assert main(["--root", str(root), "sarif", "split", str(source), "--output", str(destination), "--github-output", str(command_file)]) == 1
                assert "must not alias an output file" in errors.getvalue()
                assert output.getvalue() == ""
                assert source.read_bytes() == original
                assert snapshot(destination) == {member: b"old generation"}
                for alias in (command_file, retained):
                    assert alias.samefile(previous)
                    assert alias.read_bytes() == b"old generation"

    def test_cli_output_alias_inspection_errors_preserve_files(self, subtests):
        for failure in ("scan", "stat", "samefile"):
            with subtests.test(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source = root / "input.sarif"
                original = json.dumps(document()).encode()
                source.write_bytes(original)
                destination = root / "reports"
                previous = destination / "nested" / "old.sarif"
                previous.parent.mkdir(parents=True)
                previous.write_bytes(b"old generation")
                command_file = root / "command-file"
                command_file.hardlink_to(previous)
                assert command_file.samefile(previous)
                settings = config.parse({"sarif": {"drivers": {"Scanner": ["project."]}}}, root=root)
                original_scandir, original_stat, original_samefile = os.scandir, os.stat, Path.samefile
                inspections = []

                def scandir(path):
                    if not isinstance(path, int) and Path(path) == previous.parent:
                        inspections.append("scan")
                        raise PermissionError("cannot inspect output directory")
                    return original_scandir(path)

                def stat(path, *args, **kwargs):
                    if not isinstance(path, int) and Path(path) == previous:
                        inspections.append("stat")
                        raise PermissionError("cannot inspect output member")
                    return original_stat(path, *args, **kwargs)

                def samefile(path, other):
                    if other == previous:
                        inspections.append("samefile")
                        raise PermissionError("cannot inspect output identity")
                    return original_samefile(path, other)

                faults = {
                    "scan": attribute(os, "scandir", scandir),
                    "stat": attribute(os, "stat", stat),
                    "samefile": attribute(Path, "samefile", samefile),
                }
                errors, output = io.StringIO(), io.StringIO()
                with faults[failure], substitute("research_repo_tools.cli.config.load", returns(settings)), redirect_stdout(output), redirect_stderr(errors):
                    assert main(["--root", str(root), "sarif", "split", str(source), "--output", str(destination), "--github-output", str(command_file)]) == 1
                assert failure in inspections
                assert "cannot inspect output" in errors.getvalue()
                assert output.getvalue() == ""
                assert source.read_bytes() == original
                assert previous.read_bytes() == b"old generation"
                assert command_file.samefile(previous)
                assert command_file.read_bytes() == b"old generation"

    def test_cli_command_file_aliases_fail_before_publishing(self, subtests):
        for kind in ("source", "output", "case", "unicode", "hardlink", "symlink", "parent-symlink", "relative-symlink", "relative-parent-symlink"):
            with subtests.test(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source = root / "input.sarif"
                original = json.dumps(document()).encode()
                source.write_bytes(original)
                destination = root / "réports"
                destination.mkdir()
                previous = destination / "old.sarif"
                previous.write_bytes(b"old generation")
                settings = config.parse({"sarif": {"drivers": {"Scanner": ["project."]}}}, root=root)
                command_file = source
                link_identity = None
                if kind == "output":
                    command_file = destination / "new.sarif"
                elif kind == "case":
                    command_file = root / "RÉPORTS" / "outputs"
                elif kind == "unicode":
                    command_file = root / "re\u0301ports" / "outputs"
                elif kind == "hardlink":
                    command_file = root / "command-file"
                    command_file.hardlink_to(source)
                    assert command_file.samefile(source)
                elif kind.endswith("symlink"):
                    alias = root / "alias"
                    target = destination if "parent" in kind else source
                    try:
                        alias.symlink_to(target.name if kind.startswith("relative") else target, target_is_directory="parent" in kind)
                    except OSError as error:
                        if getattr(error, "winerror", None) == 1314:
                            continue  # Other portable alias cases still execute without link privileges.
                        raise
                    assert alias.is_symlink()
                    link_identity = (alias, alias.readlink(), target)
                    command_file = alias / "outputs" if "parent" in kind else alias
                errors = io.StringIO()
                with substitute("research_repo_tools.cli.config.load", returns(settings)), redirect_stdout(io.StringIO()), redirect_stderr(errors):
                    assert main(["--root", str(root), "sarif", "split", str(source), "--output", str(destination), "--github-output", str(command_file)]) == 1
                assert re.search(r"duplicate target paths|overlapping target paths|must be outside|must not alias the source", errors.getvalue()) is not None
                if link_identity is not None:
                    alias, link_text, target = link_identity
                    assert alias.is_symlink()
                    assert alias.readlink() == link_text
                    assert alias.samefile(target)
                if kind == "hardlink":
                    assert command_file.samefile(source)
                assert source.read_bytes() == original
                assert {path.name: path.read_bytes() for path in destination.iterdir()} == {"old.sarif": b"old generation"}
