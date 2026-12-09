from __future__ import annotations

import os
import shutil
import uuid

from distil_tool import PREVIOUS_SKILL_SHA256
from distil_tool.common import DistilError, exclusive, sha
from distil_tool.distillation import validate_skill


def file_hashes(root):
    hashes = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink():
            hashes[relative.as_posix()] = "link:" + os.readlink(path)
        elif path.is_file():
            hashes[relative.as_posix()] = sha(path.read_bytes())
    return hashes


def inside(path, home):
    if not path.resolve().is_relative_to(home):
        raise DistilError(f"Install path resolves outside the requested directory: {path}")


def previous_distil_tool(manifest, name):
    if name != "distil-tool":
        return ()
    return {*PREVIOUS_SKILL_SHA256, manifest["previous_distil_tool"]}


def deploy(home, entries):
    """Stage a complete install before publishing directories and preserve any known prior Skill."""
    home.mkdir(parents=True, exist_ok=True)
    with exclusive(home / ".distil-tool-install.lock"):
        changes = []
        for source, target, legacy in entries:
            inside(target, home)
            if target.is_symlink() or target.is_junction():
                raise DistilError(f"Install target is a link: {target}")
            if not target.exists():
                changes.append((source, target, False))
            elif target.is_dir() and file_hashes(source) == file_hashes(target):
                continue
            elif legacy and target.is_dir() and validate_skill(target)["sha256"] in legacy:
                changes.append((source, target, True))
            else:
                raise DistilError(f"Different files already exist at {target}. Use another install directory.")
        if not changes:
            print(f"Already installed in {home}")
            return

        ticket = uuid.uuid4().hex
        stage = home / f".distil-tool-stage-{ticket}"
        backup = home / "backups" / f"distil-tool-portable-{ticket}"
        inside(stage, home)
        inside(backup, home)
        stage.mkdir()
        published = []
        backups = []
        try:
            staged = []
            for index, (source, target, replace) in enumerate(changes):
                prepared = stage / str(index)
                shutil.copytree(source, prepared, symlinks=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                staged.append((prepared, target, replace))
            for prepared, target, replace in staged:
                if replace:
                    backup.mkdir(parents=True, exist_ok=True)
                    previous = backup / target.name
                    target.rename(previous)
                    backups.append((previous, target))
                prepared.rename(target)
                published.append((target, prepared))
        except OSError:
            for target, prepared in reversed(published):
                target.rename(prepared)
            for previous, target in reversed(backups):
                previous.rename(target)
            raise
        finally:
            if stage.resolve().parent == home and not stage.is_symlink() and not stage.is_junction():
                shutil.rmtree(stage)
        if backups:
            print(f"Previous installation backed up to {backup}")
    print(f"Installed both Skills in {home / 'skills'}")
    print("Open a new Codex chat and type $distil-tool or $tabular-data-cleaning.")
