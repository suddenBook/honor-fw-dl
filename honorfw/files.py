"""Saving files so that nobody ever finds half of one."""

from pathlib import Path


def write(path: str | Path, text: str) -> None:
    """Replace a file in one step. If anything goes wrong on the way, the old file stays."""
    target = Path(path)
    draft = target.with_name(f"{target.name}.new")
    try:
        draft.write_text(text, "utf-8", newline="\n")
        draft.replace(target)
    finally:
        draft.unlink(missing_ok=True)
