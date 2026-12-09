from __future__ import annotations

import argparse
import os
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "skills" / "distil-tool" / "scripts"))

from distil_tool.common import DistilError, read_json
from distil_tool.distillation import validate_skill
from install_support import deploy, previous_distil_tool


def install(home, runtime, arch):
    manifest = read_json(ROOT / "package-manifest.json")
    expected = manifest["runtime_archives"].get(arch)
    marker = runtime / ".distil-runtime-sha256"
    if (
        not expected
        or not marker.is_file()
        or marker.read_text(encoding="ascii").strip() != expected
        or not os.access(runtime / "bin/python3.14", os.X_OK)
    ):
        raise DistilError("Run Install.command from the complete extracted release.")
    runtime_id = f"python-{manifest['python_build']}-{arch}"
    entries = [(runtime, home / "distil-tool-runtime" / runtime_id, None)]
    for name, digest in manifest["skills"].items():
        source = ROOT / "skills" / name
        if validate_skill(source)["sha256"] != digest:
            raise DistilError(f"The bundled Skill does not match its fingerprint: {source}")
        legacy = previous_distil_tool(manifest, name)
        entries.append((source, home / "skills" / name, legacy))
    deploy(home, entries)


def main():
    parser = argparse.ArgumentParser(description="Install the portable Mac release into your Codex Skill directory.")
    parser.add_argument("--agents-home", type=Path, default=Path.home() / ".agents",
                        help="Directory containing the skills folder (default: ~/.agents).")
    args = parser.parse_args()
    try:
        if platform.system() != "Darwin":
            raise DistilError("This installer uses the bundled macOS Python.")
        install(args.agents_home.expanduser().resolve(), Path(sys.executable).resolve().parents[1], platform.machine())
        return 0
    except (DistilError, OSError, UnicodeError) as exc:
        print(f"Installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
