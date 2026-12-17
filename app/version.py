"""Authoritative version loader for Maono G3 Manager, Control Suite, and Daemon."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

FALLBACK_VERSION = "1.0.8"


def read_version_file(version_file: Path) -> Optional[str]:
    try:
        if version_file.is_file():
            text = version_file.read_text(encoding="utf-8").strip()
            if text:
                return text
    except OSError:
        pass
    return None


def get_version(search_roots: Optional[Iterable[Path]] = None) -> str:
    """Resolve the authoritative version from VERSION files.

    Checks any explicitly passed roots first, then the module's parent tree
    (covering both source checkouts and ~/.local/share/maono-g3/app/version.py).
    """
    candidates = []
    if search_roots:
        for root in search_roots:
            p = Path(root)
            candidates.append(p / "VERSION" if p.is_dir() else p)

    here = Path(__file__).resolve()
    candidates.extend([
        here.parents[1] / "VERSION",
        here.parent / "VERSION",
        Path.home() / ".local/share/maono-g3/VERSION",
    ])

    for candidate in candidates:
        ver = read_version_file(candidate)
        if ver:
            return ver
    return FALLBACK_VERSION
