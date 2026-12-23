def describe(*, with_tools: bool = False) -> str:
    if not with_tools:
        return CONTRACT
    import research_repo_tools

    return f"{CONTRACT} with research-repo-tools {research_repo_tools.__version__}"


CONTRACT = "unchanged scientific application"
assert describe() == CONTRACT
