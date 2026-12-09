from __future__ import annotations

import argparse
import os
import posixpath
import shutil
import struct
import sys
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

TEMPLATES = Path(__file__).resolve().parent
sys.path.insert(0, str(TEMPLATES.parents[1]))

from distil_tool import __version__
from distil_tool.common import DistilError, sha, write_json, write_text
from distil_tool.distillation import validate_skill


PYTHON_BUILD = "3.14.10-20261110"
RUNTIMES = {
    "arm64": ("f15ec3d15460dd66c2eb88639b152cd9040e7d1ece11e38bf89e8f53f0171e02", 0x0100000C),
    "x86_64": ("85f8e54798e8e6aa58d2253f013d815c5616343cc0d15cbea882fca78bdfeae2", 0x01000007),
}


def unpack_skill(archive, destination, name):
    with ZipFile(archive) as package:
        seen = set()
        for member in package.namelist():
            path = PurePosixPath(member)
            folded = member.casefold()
            if (
                len(path.parts) < 2 or path.parts[0] != name or ".." in path.parts
                or "\\" in member or ":" in member or folded in seen
            ):
                raise DistilError(f"Invalid member in {archive}: {member}")
            seen.add(folded)
        package.extractall(destination)
    return destination / name


def verify_runtime(archive, arch):
    digest, cpu = RUNTIMES[arch]
    if sha(archive.read_bytes()) != digest:
        raise DistilError(f"{arch} Python archive does not match the release checksum.")
    with tarfile.open(archive, "r:gz") as package:
        for member in package.getmembers():
            path = PurePosixPath(member.name)
            if not path.parts or path.parts[0] != "python" or ".." in path.parts:
                raise DistilError(f"Unexpected runtime path: {member.name}")
            if member.issym():
                target = posixpath.normpath(posixpath.join(str(path.parent), member.linkname))
                if not target.startswith("python/"):
                    raise DistilError(f"Runtime link escapes its folder: {member.name}")
            elif not (member.isfile() or member.isdir()):
                raise DistilError(f"Unexpected runtime member type: {member.name}")
        executable = package.getmember("python/bin/python3.14")
        if not executable.isfile() or not executable.mode & 0o111:
            raise DistilError(f"{arch} Python binary is not executable.")
        with package.extractfile(executable) as stream:
            magic, arch_code = struct.unpack("<II", stream.read(8))
        if (magic, arch_code) != (0xFEEDFACF, cpu):
            raise DistilError(f"Unexpected Mach-O architecture in {archive}.")
        if not package.getmember("python/lib/python3.14/LICENSE.txt").isfile():
            raise DistilError(f"The {arch} runtime is missing its Python license.")
    return digest


def assemble(core, example, arm64, intel, output):
    inputs = {"arm64": arm64, "x86_64": intel}
    digests = {arch: verify_runtime(path, arch) for arch, path in inputs.items()}
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="mac-portable-", dir=output.parent) as temporary:
        stage = Path(temporary)
        package = stage / "Distil-Tool"
        engine = unpack_skill(core, package / "skills", "distil-tool")
        cleaning = unpack_skill(example, package / "skills", "tabular-data-cleaning")
        original = validate_skill(engine)["sha256"]
        skill = engine / "SKILL.md"
        text = skill.read_text(encoding="utf-8")
        start = (
            "1. Resolve [the launcher](scripts/distil.py) relative to this SKILL.md. "
            "Run it with Python 3.10+ or with `uv run --no-project python` if the system Python is unavailable."
        )
        if start not in text:
            raise DistilError("The released Skill's launcher instructions changed.")
        write_text(skill, text.replace(
            start,
            "1. Resolve launchers relative to this SKILL.md. On macOS, use "
            "[the bundled launcher](scripts/distil) when available. On other setups, run "
            "[distil.py](scripts/distil.py) with Python 3.10+ or `uv run --no-project python`.",
            1,
        ))
        for name in ("Install.command", "distil-tool", "runtime.sh", "install.py", "README.md"):
            content = (TEMPLATES / name).read_text(encoding="utf-8")
            write_text(package / name, content.replace("@VERSION@", __version__))
        shutil.copyfile(TEMPLATES.parent / "install_support.py", package / "install_support.py")
        shutil.copyfile(TEMPLATES / "entrypoint.py", engine / "scripts" / "distil.py")
        launcher = (TEMPLATES / "skill-launcher").read_text(encoding="utf-8")
        write_text(engine / "scripts" / "distil", launcher.replace("@PYTHON_BUILD@", PYTHON_BUILD))
        for arch, path in inputs.items():
            write_text(package / "runtime" / f"{arch}.sha256", digests[arch] + "\n")
            shutil.copyfile(path, package / "runtime" / f"{arch}.tar.gz")
        write_json(package / "package-manifest.json", {
            "version": __version__,
            "python_build": PYTHON_BUILD,
            "runtime_archives": digests,
            "skills": {path.name: validate_skill(path)["sha256"] for path in (engine, cleaning)},
            "previous_distil_tool": original,
        })

        executables = {"Install.command", "distil-tool", "skills/distil-tool/scripts/distil"}
        archive = stage / "portable.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as target:
            for path in sorted(package.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(package).as_posix()
                member = ZipInfo(f"Distil-Tool/{relative}")
                member.create_system = 3
                member.external_attr = (0o100755 if relative in executables else 0o100644) << 16
                member.compress_type = ZIP_STORED if relative.endswith(".tar.gz") else ZIP_DEFLATED
                with path.open("rb") as src, target.open(member, "w") as dst:
                    shutil.copyfileobj(src, dst)
        with ZipFile(archive) as result:
            if result.testzip() is not None:
                raise DistilError("The portable ZIP did not pass its integrity check.")
        os.replace(archive, output)
    return output


def main():
    parser = argparse.ArgumentParser(description="Assemble the Apple Silicon and Intel macOS release.")
    for name in ("core", "example", "arm64", "intel", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    try:
        output = assemble(args.core, args.example, args.arm64, args.intel, args.out.resolve())
    except (DistilError, OSError, UnicodeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{output} ({output.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
