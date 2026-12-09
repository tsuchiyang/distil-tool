from __future__ import annotations

import argparse
import shutil
import sys
import sysconfig
import uuid
from pathlib import Path

from . import PREVIOUS_SKILL_SHA256, __version__
from .backend import Codex
from .common import DistilError, exclusive, json_text, slug
from .distillation import validate_skill
from .engine import execute, record_reviews, seed_repair, self_distill, start
from .sources import codex_home


def absolute(value):
    return Path(value).expanduser().resolve()


def locator(value):
    return value if value.startswith("https://") else str(absolute(value))


def add_runner_options(parser, *, judge=False):
    parser.add_argument("--model", help="Codex model for the author and solver")
    if judge:
        parser.add_argument("--judge-model", help="Optional different model for the blind judge")
    parser.add_argument("--timeout", type=int, default=180, help="Seconds per Codex call")


def parser_for_cli():
    parser = argparse.ArgumentParser(prog="distil-tool", description="Compile and benchmark a capability as an Agent Skill.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Research, distill, build, and evaluate a Skill")
    run.add_argument("request", nargs="?", help="Natural-language description of the desired capability")
    run.add_argument("--request-file", type=absolute, help="Read the request from a UTF-8 file")
    run.add_argument("--project", type=absolute, default=Path.cwd().resolve(), help="Workflow context root")
    run.add_argument("--out", type=absolute, help="New run directory")
    run.add_argument("--name", help="Override the Skill name with a kebab-case name")
    run.add_argument("--teacher", action="append", type=locator, default=[], help="Public HTTPS source or local document")
    run.add_argument("--context", action="append", type=locator, default=[], help="Local project file or directory")
    run.add_argument("--history", action="append", type=locator, default=[], help="Local history excerpt or report")
    run.add_argument("--no-discovery", action="store_true", help="Use only explicitly supplied teachers")
    run.add_argument("--no-context", action="store_true", help="Skip automatic project and installed Skill discovery")
    run.add_argument("--no-history", action="store_true", help="Skip automatic scoped Codex history discovery")
    run.add_argument("--benchmark", type=absolute, help="Use a benchmark suite JSON instead of generating tasks")
    run.add_argument("--repairs", type=int, default=1, help="Maximum development repair iterations")
    add_runner_options(run, judge=True)
    resume = sub.add_parser("resume", help="Continue a recorded run, reusing finished stages and trials")
    resume.add_argument("run_dir", type=absolute)
    repair = sub.add_parser("redistill", help="Repair observed failures and evaluate on fresh held-out tasks")
    repair.add_argument("run_dir", type=absolute, help="Existing run with scored failures")
    repair.add_argument("--out", type=absolute)
    repair.add_argument("--benchmark", type=absolute, help="New suite, with fresh held-out cases")
    repair.add_argument("--teacher", action="append", type=locator, default=[], help="Additional source for the failure")
    repair.add_argument("--repairs", type=int, default=1, help="Further repairs after this run's development cases")
    validate = sub.add_parser("validate", help="Check a generated Skill directory and return its fingerprint")
    validate.add_argument("skill_dir", type=absolute)
    review = sub.add_parser("review", help="Record independent human or external comparisons")
    review.add_argument("run_dir", type=absolute)
    review.add_argument("review_file", type=absolute)
    audit = sub.add_parser("self-distill", help="Write SELF_DISTILLATION_REPORT.md from Distil-Tool evidence")
    audit.add_argument("--project", type=absolute, default=Path(__file__).resolve().parents[1])
    audit.add_argument("--directory", type=absolute, default=Path.cwd().resolve())
    audit.add_argument("--result", type=absolute, action="append", default=[])
    add_runner_options(audit)
    install = sub.add_parser("install-agent-skill", help="Install the distil-tool entry point for Codex")
    install.add_argument("--target", type=absolute, default=codex_home() / "skills", help="Parent Skill directory")
    install.add_argument("--source", type=absolute, help="Path to the distil-tool Skill directory in a checkout")
    return parser


def install_agent_skill(target, source):
    if source is None:
        source = Path(__file__).resolve().parents[1] / "skills" / "distil-tool"
        if not (source / "SKILL.md").is_file():
            source = Path(sysconfig.get_path("data")) / "share" / "distil-tool" / "skill"
    if not (source / "SKILL.md").is_file():
        raise DistilError("Use a source checkout or supply its skills/distil-tool directory with --source.")
    destination = target / "distil-tool"
    target.mkdir(parents=True, exist_ok=True)
    # On Windows mkdtemp applies a private DACL. A normal mkdir inherits the
    # target directory's permissions, which remain attached after the rename.
    staging = target / f".distil-install-{uuid.uuid4().hex}"
    staging.mkdir()
    try:
        staged = staging / "distil-tool"
        shutil.copytree(source, staged, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        library = staged / "scripts" / "distil_tool"
        library.mkdir(parents=True, exist_ok=True)
        for file in sorted(Path(__file__).resolve().parent.glob("*.py")):
            shutil.copy2(file, library / file.name)
        expected = validate_skill(staged)
        with exclusive(target.parent / ".distil-tool-install.lock"):
            if destination.is_symlink():
                raise DistilError(f"Install target is a link: {destination}")
            if not destination.exists():
                staged.rename(destination)
            else:
                installed = validate_skill(destination)
                if installed != expected:
                    if installed["sha256"] not in PREVIOUS_SKILL_SHA256:
                        raise DistilError(f"Different Skill already exists at {destination}. Use a different --target.")
                    backup_dir = target.parent / "backups" / f"distil-tool-{uuid.uuid4().hex}"
                    if not backup_dir.resolve().is_relative_to(target.parent.resolve()):
                        raise DistilError(f"Backup path resolves outside the install home: {backup_dir}")
                    backup_dir.mkdir(parents=True)
                    backup = backup_dir / destination.name
                    destination.rename(backup)
                    try:
                        staged.rename(destination)
                    except OSError:
                        backup.rename(destination)
                        raise
                    print(f"Previous installation backed up to {backup}", file=sys.stderr)
    finally:
        if staging.resolve().parent == target.resolve() and not staging.is_symlink():
            shutil.rmtree(staging)
    return destination


def main(argv=None):
    parser = parser_for_cli()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "timeout", 1) < 1:
            raise DistilError("--timeout must be positive.")
        if not 0 <= getattr(args, "repairs", 1) <= 5:
            raise DistilError("--repairs must be between 0 and 5.")
        match args.command:
            case "run":
                if bool(args.request) == bool(args.request_file):
                    raise DistilError("Provide a request or --request-file.")
                request = args.request if args.request_file is None else args.request_file.read_text(encoding="utf-8-sig")
                if args.name and not slug(args.name):
                    raise DistilError("--name must be valid kebab-case with at most 64 characters.")
                if args.no_discovery and not args.teacher:
                    raise DistilError("--no-discovery needs at least one --teacher.")
                run_dir = start(args.project, args.out, request, {
                    "name": args.name, "teachers": args.teacher, "context": args.context, "history": args.history,
                    "discovery": not args.no_discovery, "auto_context": not args.no_context,
                    "auto_history": not args.no_history,
                    "benchmark": str(args.benchmark) if args.benchmark else None,
                    "model": args.model, "judge_model": args.judge_model, "timeout": args.timeout,
                    "repairs": args.repairs,
                })
                print(f"Run directory {run_dir}", file=sys.stderr, flush=True)
                result = {"run_dir": str(run_dir), **execute(run_dir)}
            case "resume":
                result = {"run_dir": str(args.run_dir), **execute(args.run_dir)}
            case "redistill":
                run_dir = seed_repair(args.run_dir, args.out, args.benchmark, args.teacher, args.repairs)
                print(f"Run directory {run_dir}", file=sys.stderr, flush=True)
                result = {"run_dir": str(run_dir), **execute(run_dir)}
            case "validate":
                result = validate_skill(args.skill_dir)
            case "review":
                result = record_reviews(args.run_dir, args.review_file)
            case "self-distill":
                path = self_distill(args.project, args.directory, args.result, Codex(args.model, args.timeout))
                result = {"report": str(path)}
            case "install-agent-skill":
                path = install_agent_skill(args.target, args.source)
                result = {"skill": str(path / "SKILL.md")}
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        print(json_text(result), end="")
        return 0
    except (DistilError, OSError, UnicodeError) as exc:
        print(f"distil-tool: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Use resume with the printed run directory.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
