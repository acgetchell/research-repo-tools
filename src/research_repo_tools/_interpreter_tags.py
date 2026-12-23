"""Read wheel tags on a managed Python with site initialization disabled."""

import sys

if __name__ == "__main__":
    # The verifier supplies its own packaging, even for a bare interpreter.
    sys.path.insert(0, sys.argv[1])
    from packaging.tags import sys_tags

    print(*sys_tags(), sep="\n")
