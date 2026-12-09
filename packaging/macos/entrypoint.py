"""Resolve the portable module and a Codex CLI available to macOS."""

import os
import shutil
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

if sys.platform == "darwin" and not os.environ.get("DISTIL_CODEX") and not shutil.which("codex"):
    user = Path.home()
    candidates = (
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        user / "Applications" / "Codex.app" / "Contents" / "Resources" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        user / ".local" / "bin" / "codex",
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            os.environ["DISTIL_CODEX"] = str(candidate)
            break

from distil_tool.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
