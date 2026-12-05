"""Lint the consumer workflows exactly as the installed template command renders them."""

from pathlib import Path
from tempfile import TemporaryDirectory

from research_repo_tools import changelog, config, zizmor
from research_repo_tools.process import run_safe_command


def main() -> int:
    """Check shipped workflow templates and the repository's Actions security policy."""
    settings = config.load(root=Path(__file__).resolve().parents[1])
    with TemporaryDirectory(prefix="rrt-workflows-") as directory:
        workflows = []
        for name in changelog.TEMPLATES:
            if name.endswith(".yml"):
                path = Path(directory) / ".github" / "workflows" / name
                changelog.write_template(path, changelog.template(name, owner="example", repository="consumer"))
                workflows.append(str(path))
        result = run_safe_command("actionlint", workflows, cwd=settings.root, capture_output=False, check=False)
        return result.returncode or zizmor.check(settings, [".github", *workflows])


if __name__ == "__main__":
    raise SystemExit(main())
