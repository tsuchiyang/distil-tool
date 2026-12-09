"""Launch from a checkout or a self-contained installed Agent Skill."""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
script = Path(__file__).resolve()
if not (script.parent / "distil_tool").is_dir():
    sys.path.insert(0, str(script.parents[3]))

from distil_tool.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
