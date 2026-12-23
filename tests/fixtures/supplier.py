"""Small published supplier, annotated tag and checkout-free consumer jobs."""

import json

REPOSITORY = "acgetchell/research-repo-tools"
COMMIT = "b" * 40
CALLER = ".github/workflows/deps.yml"
SIGNER = ".github/workflows/ci.yaml"
CALLER_POLICY = f'[[tool.research-repo-tools.toolchain.supplier-workflows]]\npath="{CALLER}"\njob="approve"\nreusable="approve.yml"\n'
SIGNER_POLICY = f'[[tool.research-repo-tools.toolchain.supplier-workflows]]\npath="{SIGNER}"\njob="sign"\nrunner="uvx"\n'


def caller(version="0.1.6", commit="a" * 40):
    return (
        "permissions: &policy {contents: read}\r\njobs:\r\n  approve:\r\n    permissions: *policy\r\n"
        f"    uses: '{REPOSITORY}/.github/workflows/approve.yml@{commit}' # v{version} keep café\r\n"
    ).encode()


def signer(*, shell=False):
    prefix = "uvx --no-config --isolated --managed-python"
    pins = "--exclude-newer 2026-12-12T02:47:01Z --from 'research-repo-tools==0.1.6' python -I"
    command = f'shell: {prefix} --python 3.15 {pins} "{{0}}"\n        run: |' if shell else f"run: |\n          {prefix} \\\n            {pins} - <<'PY'"
    return (
        (
            "jobs:\n  build:\n    steps:\n      - uses: actions/checkout@v4\n"
            f"  sign:\n    permissions: {{id-token: write}}\n    steps:\n      - uses: astral-sh/setup-uv@{'a' * 40} # v10\n"
            '        with:\n          version: "0.12.10" # uv only\n          enable-cache: false\n'
            "      - working-directory: $" + "{{ runner.temp }}\n"
            f"        {command}\n          print('never execute 0.1.6')\n" + ("" if shell else "          PY\n")
        )
        .replace("\n", "\r\n")
        .encode()
    )


def release(version, uploads=None):
    if uploads is None:
        uploads = [
            {
                "filename": name,
                "url": f"https://files.pythonhosted.org/packages/{name}",
                "packagetype": kind,
                "yanked": False,
                "size": 37,
                "digests": {"sha256": "a" * 64},
            }
            for name, kind in ((f"research_repo_tools-{version}-py3-none-any.whl", "bdist_wheel"), (f"research_repo_tools-{version}.tar.gz", "sdist"))
        ]
    tag = f"v{version}"
    api = f"https://api.github.com/repos/{REPOSITORY}"
    raw = f"https://raw.githubusercontent.com/{REPOSITORY}/{COMMIT}"
    annotated = "c" * 40
    records = {
        f"https://pypi.org/pypi/research-repo-tools/{version}/json": {
            "info": {"name": "research-repo-tools", "version": version},
            "urls": [upload | {"upload_time_iso_8601": f"2026-12-12T02:47:0{index}.123456Z"} for index, upload in enumerate(uploads)],
        },
        api: {"full_name": REPOSITORY},
        f"{api}/releases/tags/{tag}": {"tag_name": tag, "draft": False, "prerelease": False},
        f"{api}/git/ref/tags/{tag}": {"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": annotated}},
        f"{api}/git/tags/{annotated}": {"sha": annotated, "object": {"type": "commit", "sha": COMMIT}},
        f"{api}/git/commits/{COMMIT}": {"sha": COMMIT},
    }
    return {
        **{key: json.dumps(value).encode() for key, value in records.items()},
        f"{raw}/pyproject.toml": f'[project]\nname="research-repo-tools"\nversion="{version}"\n'.encode(),
        f"{raw}/.github/workflows/approve.yml": b"on: workflow_call\njobs: {}\n",
    }
