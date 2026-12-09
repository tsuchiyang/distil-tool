from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "skills" / "distil-tool" / "scripts"))

from distil_tool.common import DistilError, read_json
from distil_tool.distillation import validate_skill
from distil_tool.sources import codex_home
from install_support import deploy, file_hashes, previous_distil_tool


def install(home):
    manifest = read_json(ROOT / "package-manifest.json")
    if manifest["runtime_id"] != "python-3.14.10-amd64":
        raise DistilError("The runtime in this bundle does not match its Windows launcher.")
    runtime = ROOT / "runtime"
    if not (runtime / "python.exe").is_file() or file_hashes(runtime) != manifest["runtime_files"]:
        raise DistilError("Extract the complete ZIP before installing. The bundled runtime is incomplete.")
    entries = [(runtime, home / "distil-tool-runtime" / manifest["runtime_id"], None)]
    for name, digest in manifest["skills"].items():
        skill = ROOT / "skills" / name
        if validate_skill(skill)["sha256"] != digest:
            raise DistilError(f"The bundled Skill does not match its fingerprint: {skill}")
        legacy = previous_distil_tool(manifest, name)
        entries.append((skill, home / "skills" / name, legacy))

    deploy(home, entries)


def main():
    parser = argparse.ArgumentParser(description="Install the portable Distil-Tool bundle for this Codex user.")
    parser.add_argument("--codex-home", type=Path, default=codex_home(), help="Override the Codex user directory.")
    args = parser.parse_args()
    try:
        if os.name != "nt":
            raise DistilError("This installer uses the Windows x64 Python runtime.")
        install(args.codex_home.expanduser().resolve())
        return 0
    except (DistilError, OSError, UnicodeError) as exc:
        print(f"Installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
