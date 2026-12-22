"""Record release checks and simulate changes to permissions and declarations."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    (stage,) = sys.argv[1:]
    if stage != "tool-version":
        with Path("calls").open("ab") as stream:
            stream.write(f"{stage}\n".encode())
    match stage:
        case "tool-version" | "version":
            print(Path(stage).read_text(encoding="utf-8").strip())
        case "checked":
            sys.exit(os.name != "nt" and not os.access(__file__, os.X_OK))
        case "ordinary":
            with Path("checks.toml").open("ab") as stream:
                stream.write(b"# changed\n")
        case "unit" | "stress" | "slow":
            sys.exit(stage == os.environ.get("FAIL_STAGE"))
        case _:
            raise ValueError(f"unknown release check: {stage}")
