from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path


class DistilError(Exception):
    """An actionable input, runtime, or validation error."""


def sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def json_text(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise DistilError(f"Cannot read JSON at {path}: {exc}") from exc


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(data)
        except BaseException:
            tmp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def write_json(path: Path, data) -> None:
    write_text(path, json_text(data))


@contextmanager
def exclusive(path: Path):
    """Release the OS lock even if a process terminates during a run."""
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DistilError(f"A run is already writing in {path.parent}") from exc
        yield


def slug(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 64
        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) is not None
        and value not in {"con", "prn", "aux", "nul"}
        and re.fullmatch(r"(?:com|lpt)[0-9]", value) is None
    )


STRING = {"type": "string"}
BOOL = {"type": "boolean"}


def array(item):
    return {"type": "array", "items": item}


def enum(*options):
    return {"type": "string", "enum": list(options)}


def object_schema(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def check_schema(value, schema, where="response") -> None:
    """Validate the small JSON Schema subset used at the runner boundary."""
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict) or set(value) != set(schema["properties"]):
            raise DistilError(f"Unexpected fields in {where}")
        for key, child in schema["properties"].items():
            check_schema(value[key], child, f"{where}.{key}")
    elif kind == "array":
        if not isinstance(value, list):
            raise DistilError(f"{where} must be an array")
        for index, item in enumerate(value):
            check_schema(item, schema["items"], f"{where}[{index}]")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise DistilError(f"{where} must be a boolean")
    elif kind == "string":
        if not isinstance(value, str) or ("enum" in schema and value not in schema["enum"]):
            raise DistilError(f"Invalid value at {where}")
