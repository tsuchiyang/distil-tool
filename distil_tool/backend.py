from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .common import DistilError, check_schema, sha, write_json


class RunnerError(DistilError):
    pass


@dataclass(frozen=True)
class Codex:
    model: str | None = None
    timeout: int = 180

    def __post_init__(self):
        executable = shutil.which(os.environ.get("DISTIL_CODEX", "codex"))
        if not executable:
            raise RunnerError("Codex CLI is unavailable. Install Codex and sign in, or set DISTIL_CODEX.")
        # npm's Windows shim is not used as a shell command. Prefer the native binary.
        if Path(executable).suffix.lower() in {".cmd", ".bat", ".ps1"}:
            raise RunnerError("Set DISTIL_CODEX to the native Codex executable (codex.exe on Windows).")
        object.__setattr__(self, "executable", executable)

    def run(self, prompt, *, schema=None, images=(), web=False):
        """Run each author, solver, or judge in a fresh, ephemeral process."""
        with tempfile.TemporaryDirectory(prefix="distil-codex-") as work:
            root = Path(work)
            last = root / "answer.txt"
            command = [
                self.executable, "exec", "--ignore-user-config", "--disable", "hooks",
                "--disable", "plugins", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--color", "never", "--json",
                "-c", "project_doc_max_bytes=0",
                "-c", f'web_search="{"live" if web else "disabled"}"',
                "-c", 'model_reasoning_effort="low"',
                "--output-last-message", str(last),
            ]
            if self.model:
                command.extend(("--model", self.model))
            if schema is not None:
                schema_file = root / "schema.json"
                write_json(schema_file, schema)
                command.extend(("--output-schema", str(schema_file)))
            for image in images:
                command.extend(("--image", str(Path(image).resolve())))
            command.append("-")
            try:
                result = subprocess.run(
                    command, input=prompt.encode("utf-8"),
                    capture_output=True, cwd=root, timeout=self.timeout, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RunnerError(f"Codex did not finish within {self.timeout}s.") from exc
            except OSError as exc:
                raise RunnerError(f"Could not launch Codex: {exc}") from exc

            receipt = {
                "runner": "codex exec",
                "model_requested": self.model,
                "session_id": None,
                "prompt_sha256": sha(prompt),
                "web_searches": 0,
                "tool_calls": [],
            }
            error = ""
            for line in result.stdout.decode("utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                match event.get("type"):
                    case "thread.started":
                        receipt["session_id"] = event.get("thread_id")
                    case "item.completed":
                        kind = event.get("item", {}).get("type")
                        if kind == "web_search":
                            receipt["web_searches"] += 1
                        if kind in {"command_execution", "file_change", "mcp_tool_call"}:
                            receipt["tool_calls"].append(kind)
                    case "turn.completed":
                        receipt["usage"] = event.get("usage")
                    case "error" | "turn.failed":
                        error = event.get("message") or event.get("error", {}).get("message", "")
            if result.returncode or not last.is_file():
                safe_error = " ".join(str(error).split())[:280]
                detail = f" {safe_error}" if safe_error else ""
                raise RunnerError(f"Codex returned no result (exit {result.returncode}).{detail}")
            answer = last.read_text(encoding="utf-8-sig").strip()
            if not answer:
                raise RunnerError("Codex returned an empty answer.")
            receipt["answer_sha256"] = sha(answer)
            if schema is not None:
                try:
                    answer = json.loads(answer)
                except ValueError as exc:
                    raise DistilError("Codex result was not valid JSON.") from exc
                check_schema(answer, schema)
            return answer, receipt
