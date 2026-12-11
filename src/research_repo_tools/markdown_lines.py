"""Check raw Markdown line lengths using Unicode characters in every locale."""

import sys
from pathlib import Path

from research_repo_tools._diagnostics import CommandParser, workflow_diagnostic
from research_repo_tools.text_lines import _overlong_lines

MAX_LINE_LENGTH = 160


def main(argv: list[str] | None = None) -> int:
    """Preserve the existing explicit-path Markdown policy and table exemption."""
    parser = CommandParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args(argv)
    failed = False
    for path in args.files:
        try:
            violations = [violation for line, violation in _overlong_lines(path, limit=MAX_LINE_LENGTH) if not line.startswith("|")]
            for violation in violations:
                print(workflow_diagnostic(str(violation)), file=sys.stderr)
                failed = True
        except (OSError, UnicodeError, ValueError) as error:
            print(workflow_diagnostic(f"{path}: {error}"), file=sys.stderr)
            failed = True
    if failed:
        print("Markdown raw line-length check failed.", file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
