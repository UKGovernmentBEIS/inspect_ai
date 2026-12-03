"""Locate the built log viewer."""

from pathlib import Path

_DIST_DIR = Path(__file__).parent / "dist"


def resolve_dist_directory() -> Path:
    """Return the directory holding the built log viewer.

    Raises:
        RuntimeError: If the directory has no built viewer (no `index.html`).
    """
    if not (_DIST_DIR / "index.html").is_file():
        raise RuntimeError(
            f"The log viewer is not built: {_DIST_DIR / 'index.html'} is missing.\n"
            "Build it from the ts-mono submodule (run from the repository root):\n"
            "  git submodule update --init src/inspect_ai/_view/ts-mono\n"
            "  cd src/inspect_ai/_view/ts-mono\n"
            "  pnpm install\n"
            "  pnpm --filter @meridianlabs/log-viewer build"
        )
    return _DIST_DIR
