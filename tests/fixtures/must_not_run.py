"""Leave evidence of an unexpected import even if a startup hook error is suppressed."""

from pathlib import Path

Path(__file__).with_suffix(".executed").touch()
print("UNTRUSTED-SITE-STARTUP")
raise SystemExit(f"Unexpected execution of {__file__}")
