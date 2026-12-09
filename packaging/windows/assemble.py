from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from distil_tool import __version__
from distil_tool.common import DistilError, sha, write_json, write_text
from distil_tool.distillation import validate_skill


RUNTIME_ID = "python-3.14.10-amd64"
RUNTIME_SHA256 = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"

INSTALL_CMD = r"""
@echo off
setlocal
"%~dp0runtime\python.exe" -B -X utf8 "%~dp0install.py" %*
set "DISTIL_EXIT=%errorlevel%"
if "%~1"=="" pause
exit /b %DISTIL_EXIT%
"""

PORTABLE_CMD = r"""
@echo off
setlocal
"%~dp0runtime\python.exe" -B -X utf8 "%~dp0skills\distil-tool\scripts\distil.py" %*
exit /b %errorlevel%
"""

SKILL_CMD = r"""
@echo off
setlocal
set "DISTIL_PORTABLE_PY=%~dp0..\..\..\distil-tool-runtime\python-3.14.10-amd64\python.exe"
if not exist "%DISTIL_PORTABLE_PY%" set "DISTIL_PORTABLE_PY=%~dp0..\..\..\runtime\python.exe"
if not exist "%DISTIL_PORTABLE_PY%" (
    >&2 echo Bundled Python was not found. Run Install.cmd or use distil.py with Python 3.10+.
    exit /b 1
)
"%DISTIL_PORTABLE_PY%" -B -X utf8 "%~dp0distil.py" %*
exit /b %errorlevel%
"""

PORTABLE_PY = '''"""Use the bundled modules with either embedded or standard Python."""

from pathlib import Path
import os
import shutil
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

if os.name == "nt" and not os.environ.get("DISTIL_CODEX") and not shutil.which("codex.exe"):
    local = os.environ.get("LOCALAPPDATA")
    if local:
        desktop_bin = Path(local) / "OpenAI" / "Codex" / "bin"
        candidates = [p for p in desktop_bin.glob("*/codex.exe") if p.is_file()]
        direct = desktop_bin / "codex.exe"
        if direct.is_file():
            candidates.append(direct)
        if candidates:
            os.environ["DISTIL_CODEX"] = str(max(candidates, key=lambda p: p.stat().st_mtime_ns))

from distil_tool.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
'''

README = """# Distil-Tool {version} · Windows x64

包含 Distil-Tool、已测试的表格数据清洗 Skill 和内置 Python。请在目标机器上使用已登录的 Codex。生成和评测 Skill 时需要联网。

Distil-Tool 会先查找本地 Skill 和 skills.sh 上的候选，再按实际覆盖判断复用或生成。查找使用随包 Python，无需另装 Node.js。

## 安装到 Codex

1. 完整解压 ZIP，然后双击 `Install.cmd`。
2. 打开一个新的 Codex 聊天。生成新 Skill 时输入 `$distil-tool 我要做一个摄影构图 Skill`。清洗表格时，附上 CSV 或 Excel 文件并输入 `$tabular-data-cleaning 清洗这份表格，给我清洗副本和异常行清单`。

安装默认使用 `CODEX_HOME`，或当前用户的 `.codex` 目录。自定义位置可在终端运行 `.\\Install.cmd --codex-home "E:\\我的 Codex"`。重复安装会识别相同文件。从 0.1.1 升级时，安装器会备份此前发布的原版或移植版 Distil-Tool。

## 直接运行

在 PowerShell 中从解压目录运行以下命令。`--project` 可指定实际工作目录。

```powershell
.\\Distil-Tool.cmd --version
.\\Distil-Tool.cmd run "我要做一个数据清洗 Skill" --project "E:\\我的项目"
```

安装和运行使用随包 Python，无需另装 Python 或 uv。若 Codex CLI 安装在自定义位置，可将 `DISTIL_CODEX` 指向其 `codex.exe`。

## 随包内容

- `skills/distil-tool` 包含编译、评测、重蒸馏和恢复运行的命令行程序。
- `skills/tabular-data-cleaning` 是已验证的 CSV／Excel 清洗 Skill，包含字段标准化、业务键冲突、异常行隔离和对账流程。
- `runtime/LICENSE.txt` 是随包 Python 的许可证。 [Python 3.14.10 Windows 嵌入包](https://www.python.org/downloads/release/python-31410/)
"""


def unpack(archive, destination, top=None):
    seen = set()
    with ZipFile(archive) as package:
        for info in package.infolist():
            if info.is_dir():
                continue
            path = PurePosixPath(info.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in info.filename or ":" in info.filename:
                raise DistilError(f"Invalid archive member: {info.filename}")
            if top is not None:
                if len(path.parts) < 2 or path.parts[0] != top:
                    raise DistilError(f"Unexpected Skill archive member: {info.filename}")
                path = PurePosixPath(*path.parts[1:])
            key = path.as_posix().casefold()
            if key in seen:
                raise DistilError(f"Repeated archive member: {info.filename}")
            seen.add(key)
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(info) as source, target.open("wb") as stream:
                shutil.copyfileobj(source, stream)


def write_cmd(path, contents):
    path.write_bytes((contents.strip() + "\n").replace("\n", "\r\n").encode("ascii"))


def assemble(core, example, runtime, output):
    if sha(runtime.read_bytes()) != RUNTIME_SHA256:
        raise DistilError("Python runtime does not match the published checksum.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="portable-", dir=output.parent) as temporary:
        stage = Path(temporary)
        package = stage / "Distil-Tool"
        engine = package / "skills" / "distil-tool"
        cleaning = package / "skills" / "tabular-data-cleaning"
        unpack(core, engine, "distil-tool")
        unpack(example, cleaning, "tabular-data-cleaning")
        unpack(runtime, package / "runtime")
        if not (package / "runtime" / "LICENSE.txt").is_file():
            raise DistilError("The runtime archive is missing its license.")
        original = validate_skill(engine)["sha256"]
        entry = engine / "SKILL.md"
        text = entry.read_text(encoding="utf-8")
        start = (
            "1. Resolve [the launcher](scripts/distil.py) relative to this SKILL.md. "
            "Run it with Python 3.10+ or with `uv run --no-project python` if the system Python is unavailable."
        )
        if start not in text:
            raise DistilError("The released Skill's launcher instructions changed.")
        write_text(entry, text.replace(
            start,
            "1. Resolve launchers relative to this SKILL.md. On Windows, use "
            "[the bundled launcher](scripts/distil.cmd) when available. On other setups, run "
            "[distil.py](scripts/distil.py) with Python 3.10+ or `uv run --no-project python`.",
            1,
        ))
        write_text(engine / "scripts" / "distil.py", PORTABLE_PY)
        write_cmd(engine / "scripts" / "distil.cmd", SKILL_CMD)
        write_cmd(package / "Distil-Tool.cmd", PORTABLE_CMD)
        write_cmd(package / "Install.cmd", INSTALL_CMD)
        shutil.copyfile(Path(__file__).with_name("install.py"), package / "install.py")
        shutil.copyfile(Path(__file__).parents[1] / "install_support.py", package / "install_support.py")
        write_text(package / "README.md", README.format(version=__version__))
        write_json(package / "package-manifest.json", {
            "version": __version__,
            "runtime_id": RUNTIME_ID,
            "runtime_archive_sha256": RUNTIME_SHA256,
            "runtime_files": {
                p.relative_to(package / "runtime").as_posix(): sha(p.read_bytes())
                for p in sorted((package / "runtime").rglob("*")) if p.is_file()
            },
            "skills": {p.name: validate_skill(p)["sha256"] for p in (engine, cleaning)},
            "previous_distil_tool": original,
        })
        archive = stage / "portable.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED, compresslevel=6) as target:
            for file in sorted(package.rglob("*")):
                if file.is_file():
                    info = ZipInfo(file.relative_to(stage).as_posix())
                    info.compress_type = ZIP_DEFLATED
                    target.writestr(info, file.read_bytes(), compresslevel=6)
        with ZipFile(archive) as result:
            if result.testzip() is not None:
                raise DistilError("The portable ZIP did not pass its integrity check.")
        os.replace(archive, output)
    return output


def main():
    parser = argparse.ArgumentParser(description="Assemble the Windows x64 portable release.")
    for name in ("core", "example", "runtime", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    options = parser.parse_args()
    try:
        output = assemble(options.core, options.example, options.runtime, options.out.resolve())
    except (DistilError, OSError, UnicodeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{output} ({output.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
