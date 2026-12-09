from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from . import __version__
from .audit import review_contract, review_grounding
from .backend import Codex
from .common import DistilError, exclusive, json_text, read_json, sha, slug, write_json, write_text
from .discovery import discover_existing, selected_skill
from .distillation import active_decisions, compile_files, distill, fingerprint, research, validate_skill, write_skill
from .evaluation import (
    author_suite, blind_packet, evaluate_split, failures_for_repair, freeze_suite,
    review_failures, run_checks, summarize,
)
from .sources import Corpus, collect_context


def start(project, out, request, options):
    if not request.strip():
        raise DistilError("Describe the reusable capability you want.")
    if not project.is_dir():
        raise DistilError(f"Project directory does not exist: {project}")
    if out is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = project / ".distil" / "runs" / f"{stamp}-{uuid.uuid4().hex[:8]}"
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise DistilError(f"Run directory already exists. Use resume: {out}") from exc
    write_json(out / "request.json", {
        "engine_version": __version__, "project": str(project), "request": request, **options,
    })
    return out


def snapshot(run_dir, stem, build):
    path = run_dir / f"{stem}.json"
    if path.is_file():
        return read_json(path)
    value = build()
    write_json(path, value)
    return value


def assemble_corpus(manifest, plan, discover=None):
    corpus = Corpus(plan["keywords"])
    teacher_specs = [{"locator": locator} for locator in manifest["teachers"]]
    teacher_specs.extend({"locator": source["url"], "title": source["title"]} for source in plan["sources"])
    for spec in teacher_specs:
        corpus.ingest(spec, "teacher")
    request = manifest["request"]
    corpus.add("context", "current-request", "User's current request", request,
               sha(request), budget=3200, line_basis="request")
    collect_context(
        corpus, Path(manifest["project"]), manifest["context"], manifest["history"],
        auto_context=manifest["auto_context"], auto_history=manifest["auto_history"],
    )
    if discover:
        discovery = discover(corpus.payload())
        # Catalog bundles are evidence. Only bounded entry text joins the teacher corpus.
        for teacher in discovery["public_teachers"]:
            digest = sha(teacher["entry"])
            if not any(source["kind"] == "teacher" and source["sha256"] == digest for source in corpus.sources):
                corpus.add("teacher", teacher["locator"], teacher["title"], teacher["entry"], digest,
                           budget=7200, line_basis="SKILL.md from the catalog snapshot")
    return corpus.payload()


def seed_repair(origin, out, benchmark, teachers, repairs):
    manifest = read_json(origin / "request.json")
    result = read_json(origin / "result.json")
    artifact = result.get("artifact")
    if not artifact or result["status"] == "inconclusive":
        raise DistilError("Re-distillation needs a compiled candidate with scored failures.")
    trials = [read_json(origin / path) for path in result["trials"]]
    attempt_dir = origin / "attempts" / f"{artifact['attempt']:02d}"
    suite = read_json(origin / "benchmark.json")["suite"]
    contract_path = origin / "benchmark-contract.json"
    issues = read_json(contract_path)["issues"] if contract_path.is_file() else []
    failures = failures_for_repair(trials, suite, origin, attempt_dir, issues)
    if not failures:
        raise DistilError("There are no scored capability failures to repair. See the benchmark contract if grading was disputed.")
    skill = origin / artifact["skill_dir"]
    if validate_skill(skill)["sha256"] != artifact["skill_sha256"]:
        raise DistilError("The recorded skill no longer matches its evaluated fingerprint.")
    previous = read_json(attempt_dir / "distillation.json")["ir"]
    compiled = (skill / "SKILL.md").read_text(encoding="utf-8")
    diagnostics = read_json(origin / result["failure_review"])["diagnoses"] if result.get("failure_review") else []
    for failure in failures:
        failure["diagnoses"] = [row for row in diagnostics if row["case_id"] == failure["case_id"]]
    planned = read_json(origin / "research.json")
    corpus = Corpus(planned["plan"]["keywords"], read_json(origin / "corpus.json"))
    for teacher in teachers:
        corpus.ingest({"locator": teacher}, "teacher")
    old_seed = origin / "repair-seed.json"
    prior_tasks = read_json(old_seed)["prior_tasks"] if old_seed.is_file() else []
    options = {key: value for key, value in manifest.items() if key not in {"project", "request", "engine_version"}}
    options.update({"benchmark": str(benchmark) if benchmark else None, "repairs": repairs,
                    "teachers": [*options["teachers"], *teachers]})
    run_dir = start(Path(manifest["project"]), out, manifest["request"], options)
    write_json(run_dir / "research.json", planned)
    write_json(run_dir / "corpus.json", corpus.payload())
    discovery_path = origin / "skill-discovery.json"
    if discovery_path.is_file():
        write_json(run_dir / discovery_path.name, read_json(discovery_path))
    write_json(run_dir / "repair-seed.json", {
        "origin": str(origin), "previous": previous, "failures": failures,
        "prior_compiled_skill": compiled, "prior_skill_sha256": artifact["skill_sha256"],
        "prior_tasks": list(dict.fromkeys([*prior_tasks, *(case["task"] for case in suite["cases"])])),
    })
    return run_dir


def execute(run_dir):
    manifest = read_json(run_dir / "request.json")
    if manifest.get("engine_version") not in {"0.1.0", "0.1.1", __version__}:
        raise DistilError("Resume this run with the Distil-Tool version that created it.")
    with exclusive(run_dir / ".lock"):
        try:
            return _execute(run_dir, manifest)
        except (DistilError, OSError) as exc:
            write_json(run_dir / "last-error.json", {
                "at": datetime.now(timezone.utc).isoformat(), "error": str(exc),
            })
            raise


def _execute(run_dir, manifest):
    final = run_dir / "result.json"
    if final.is_file():
        previous_result = read_json(final)
        if previous_result["status"] != "inconclusive":
            recorded_reference = previous_result.get("existing_skill")
            if recorded_reference:
                frozen_reference = selected_skill(read_json(run_dir / "skill-discovery.json"))
                if not frozen_reference or any(
                    frozen_reference[key] != recorded_reference[key] for key in ("id", "sha256")
                ):
                    raise DistilError("The existing Skill snapshot differs from the evaluated content.")
            artifact = previous_result.get("artifact")
            if artifact and (
                validate_skill(run_dir / artifact["skill_dir"])["sha256"] != artifact["skill_sha256"]
                or not (run_dir / artifact["archive"]).is_file()
                or artifact.get("archive_sha256") and sha((run_dir / artifact["archive"]).read_bytes()) != artifact["archive_sha256"]
            ):
                raise DistilError("The finished Skill changed after evaluation. Start a new run to evaluate it.")
            return previous_result
    runner = Codex(manifest["model"], manifest["timeout"])
    judge = Codex(manifest["judge_model"] or manifest["model"], manifest["timeout"])
    request = manifest["request"]
    independent_reviews = manifest["engine_version"] != "0.1.0"

    def make_plan():
        plan, receipt = research(runner, request, manifest["discovery"])
        if manifest["name"]:
            plan["name"] = manifest["name"]
        return {"plan": plan, "receipt": receipt}

    planned = snapshot(run_dir, "research", make_plan)
    plan = planned["plan"]
    discovery_path = run_dir / "skill-discovery.json"

    def discover(payload):
        return snapshot(run_dir, "skill-discovery", lambda: discover_existing(
            runner, request, plan, payload, manifest["discovery"],
        ))

    corpus = snapshot(run_dir, "corpus", lambda: assemble_corpus(
        manifest, plan, discover if manifest["engine_version"] == __version__ else None,
    ))
    discovery = read_json(discovery_path) if discovery_path.is_file() else {}
    existing = selected_skill(discovery)
    existing_files = existing["files"] if existing else None
    reference = {key: value for key, value in existing.items() if key != "files"} if existing else None
    sources = corpus["sources"]
    has_teacher = any(source["kind"] == "teacher" for source in sources)
    if not has_teacher and (not existing or existing["coverage"] != "full"):
        # Retry unavailable network sources on the next explicit resume.
        (run_dir / "corpus.json").unlink()
        write_json(run_dir / "source-gaps.json", corpus["gaps"])
        raise DistilError("No readable teacher evidence. See source-gaps.json or start with a verified --teacher.")
    seed_path = run_dir / "repair-seed.json"
    seed = read_json(seed_path) if seed_path.is_file() else {}

    def freeze_new_cases(raw, basedir):
        frozen = freeze_suite(raw, basedir, run_dir)
        prior = {" ".join(task.casefold().split()) for task in seed.get("prior_tasks", ())}
        if any(
            case["split"] == "holdout" and " ".join(case["task"].casefold().split()) in prior
            for case in frozen["cases"]
        ):
            raise DistilError("Re-distillation requires new held-out tasks. Previously exercised tasks can be used in development.")
        return frozen

    def check_contract(cases):
        record = review_contract(judge, cases)
        reference_checks = {}
        for case in cases["cases"]:
            if "reference_answer" not in case or not case["checks"]:
                continue
            findings = run_checks(case["reference_answer"], case["checks"])
            reference_checks[case["id"]] = findings
            for criterion, finding in findings.items():
                if not finding["pass"]:
                    record["issues"].append({
                        "case_id": case["id"], "criterion": criterion, "task_excerpt": "",
                        "reason": f"The supplied reference answer fails this check. {finding['evidence']}",
                    })
        return {**record, "reference_checks": reference_checks}

    def make_suite():
        if manifest["benchmark"]:
            file = Path(manifest["benchmark"])
            return {"suite": freeze_new_cases(read_json(file), file.parent), "author_receipt": None}
        prior_tasks = seed.get("prior_tasks", ())
        raw, receipt = author_suite(runner, request, plan, prior_tasks)
        frozen = freeze_new_cases(raw, run_dir)
        if not independent_reviews:
            return {"suite": frozen, "author_receipt": receipt}
        review = check_contract(frozen)
        if review["issues"]:
            write_json(run_dir / "benchmark-initial.json", {
                "suite": frozen, "contract": review, "author_receipt": receipt,
            })
            raw, receipt = author_suite(
                runner, request, plan, prior_tasks, {"draft": raw, "issues": review["issues"]},
            )
            frozen = freeze_new_cases(raw, run_dir)
            review = check_contract(frozen)
        return {"suite": frozen, "author_receipt": receipt, "contract": review}

    prepared = snapshot(run_dir, "benchmark", make_suite)
    suite = prepared["suite"]
    contract = {"issues": []}
    if independent_reviews:
        contract = snapshot(run_dir, "benchmark-contract", lambda: prepared.get("contract") or check_contract(suite))
        if contract["suite_sha256"] != sha(json_text(suite)):
            raise DistilError("The frozen benchmark changed after its contract review. Start a new run.")
    development = [case for case in suite["cases"] if case["split"] == "dev"]
    holdout = [case for case in suite["cases"] if case["split"] == "holdout"]
    attempts = []
    best = None
    previous = seed.get("previous")
    failures = seed.get("failures", [])
    prior_compiled = seed.get("prior_compiled_skill")
    limitations = []
    if contract["issues"]:
        limitations.append(
            "Benchmark contract findings need resolution before validation. Affected criteria do not drive Skill repairs."
        )

    def evaluate_reuse(ir):
        reference_dir = run_dir / "reference-evaluation"
        selected_reference = {"id": existing["id"], "sha256": existing["sha256"]}
        frozen = snapshot(run_dir, "reference-selection", lambda: selected_reference)
        if frozen != selected_reference:
            raise DistilError("Existing Skill selection changed after evaluation opened. Start a fresh run.")
        dev_trials = evaluate_split(runner, judge, development, existing_files, run_dir, reference_dir,
                                    text_bundle=True)
        dev = summarize(dev_trials)
        held = None
        trials = dev_trials
        if dev["scored_cases"] == dev["planned_cases"]:
            held_trials = evaluate_split(runner, judge, holdout, existing_files, run_dir, reference_dir,
                                         text_bundle=True)
            held = summarize(held_trials)
            trials = [*dev_trials, *held_trials]
        complete = held is not None and held["scored_cases"] == held["planned_cases"]
        covered = (
            complete and existing["coverage"] == "full" and not contract["issues"]
            and all(summary["task_success"]["with"] == summary["planned_cases"] for summary in (dev, held))
        )
        status = "already_covered" if covered else "candidate" if complete else "inconclusive"
        reuse_limits = list(limitations)
        if not complete:
            reuse_limits.append("The existing Skill comparison has unscored cases. Resume to retry.")
        elif not covered:
            reuse_limits.append("The existing Skill did not establish full coverage of the request.")
        write_json(run_dir / "blind-review.json", blind_packet(run_dir, reference_dir, suite, trials))
        return finish(
            run_dir, planned, corpus, status=status, ir=ir, limitations=reuse_limits,
            development=dev, holdout=held, existing_skill=reference, evaluation_mode="existing_only",
            recommendation="reuse" if covered else "undecided",
            validation_scope={
                "archive_integrity": "not_applicable", "skill_delivery": "inline_bundle",
                "observed_output": "paired_agent_answers", "skills_compared": ["without", "existing"],
                "native_skill_invocation": "outside_benchmark", "target_environment_effects": "outside_benchmark",
                "image_fixture_cases": sum(any(f["image"] for f in case["fixtures"]) for case in suite["cases"]),
                "scored_pairs": sum(row["status"] == "scored" for row in trials),
                "benchmark_contract": "benchmark-contract.json" if independent_reviews else None,
                "benchmark_contract_issues": len(contract["issues"]),
            },
            trials=[f"reference-evaluation/trials/{row['case_id']}.json" for row in trials],
        )

    if not has_teacher:
        return evaluate_reuse({"outcome": plan["objective"], "teachers": [], "decisions": []})

    incomplete_development = False
    for number in range(1, manifest["repairs"] + 2):
        attempt_dir = run_dir / "attempts" / f"{number:02d}"

        def make_candidate():
            feedback = []
            for revision in range(1, 3):
                ir, anchors, receipt = distill(
                    runner, request, plan, corpus, previous, failures, feedback, prior_compiled,
                    existing=reference,
                )
                candidate = {"ir": ir, "anchors": anchors, "receipt": receipt}
                if not independent_reviews:
                    return candidate
                files = compile_files(ir, anchors, corpus) if active_decisions(ir) else {}
                grounding = review_grounding(judge, ir, anchors, corpus, files)
                candidate["grounding"] = {**grounding, "skill_sha256": fingerprint(files)}
                if not grounding["issues"]:
                    return candidate
                by_id = {rule["id"]: rule for rule in ir["decisions"]}
                feedback = [
                    {**issue, "draft_trigger": by_id[issue["decision"]]["trigger"],
                     "draft_action": by_id[issue["decision"]]["action"]}
                    for issue in grounding["issues"]
                ]
                write_json(attempt_dir / f"grounding-review-{revision}.json", candidate["grounding"])
            raise DistilError(
                f"The candidate still has {len(feedback)} material source-grounding issues. "
                f"See the grounding reviews in {attempt_dir}."
            )

        try:
            candidate = snapshot(attempt_dir, "distillation", make_candidate)
            ir = candidate["ir"]
            if not active_decisions(ir):
                if best is None:
                    if existing:
                        return evaluate_reuse(ir)
                    status = "already_covered" if any(d["disposition"] == "reuse" for d in ir["decisions"]) else "candidate"
                    return finish(
                        run_dir, planned, corpus, status=status, ir=ir,
                        limitations=["No evidence-backed new or extended capability was established."],
                    )
                limitations.append("Re-distillation did not establish a replacement capability.")
                break
            files = compile_files(ir, candidate["anchors"], corpus)
        except DistilError as exc:
            if best is None:
                raise
            limitations.append(f"Repair attempt {number} could not be compiled: {exc}")
            break
        skill_digest = fingerprint(files)
        if independent_reviews and candidate["grounding"]["skill_sha256"] != skill_digest:
            raise DistilError("The compiled Skill differs from the independently reviewed content.")
        if any(row["skill_sha256"] == skill_digest for row in attempts):
            limitations.append("Re-distillation produced identical Skill content. Earlier results still apply.")
            break
        name = plan["name"]
        skill_dir = attempt_dir / name
        archive = attempt_dir / f"{name}.skill"
        write_skill(skill_dir, name, files, archive)
        dev_trials = evaluate_split(runner, judge, development, files, run_dir, attempt_dir, existing=existing_files)
        dev = summarize(dev_trials)
        attempts.append({"attempt": number, "skill_sha256": skill_digest, "development": dev,
                         "repairs": ir["repairs"]})
        rank = (
            dev["scored_cases"] == dev["planned_cases"], -dev["required_regressions"],
            -dev.get("existing_comparison", {}).get("required_regressions", 0),
            dev["task_success"]["with"],
            dev.get("existing_comparison", {}).get("criteria_improved", 0)
            - dev.get("existing_comparison", {}).get("criteria_regressed", 0),
            dev["criteria_improved"] - dev["criteria_regressed"],
        )
        if best is None or rank > best["rank"]:
            best = {"rank": rank, "attempt": number, "files": files, "dir": attempt_dir,
                    "ir": ir, "development": dev_trials}
        if dev["scored_cases"] < dev["planned_cases"]:
            limitations.append("Development evaluation has unscored cases. See trial receipts and resume to retry.")
            incomplete_development = True
            break
        failures = failures_for_repair(dev_trials, suite, run_dir, attempt_dir, contract["issues"])
        if not failures:
            break
        previous = ir
        prior_compiled = files["SKILL.md"]

    # Freeze the best development candidate before opening any held-out task to a solver.
    name = plan["name"]
    attempt_dir = best["dir"]
    selected = {"attempt": best["attempt"], "skill_sha256": fingerprint(best["files"])}
    selection_file = run_dir / "selection.json"
    selection_record = {**selected, "existing_skill_sha256": existing["sha256"]} if existing else selected
    if selection_file.is_file() and read_json(selection_file) != selection_record:
        raise DistilError("Candidate selection changed after holdout opened. Start a fresh run.")
    dev = summarize(best["development"])
    trials = best["development"]
    held = None
    if incomplete_development:
        status = "inconclusive"
    else:
        write_json(selection_file, selection_record)
        holdout_trials = evaluate_split(runner, judge, holdout, best["files"], run_dir, attempt_dir,
                                        existing=existing_files)
        trials = [*trials, *holdout_trials]
        held = summarize(holdout_trials)
        if held["scored_cases"] < held["planned_cases"]:
            status = "inconclusive"
            limitations.append("Held-out evaluation has unscored cases. Resume to retry the incomplete trials.")
        elif (
            dev["task_success"]["with"] == dev["planned_cases"]
            and held["task_success"]["with"] == held["planned_cases"]
            and held["required_regressions"] == 0
            and held["criteria_improved"] > held["criteria_regressed"]
            and not contract["issues"]
        ):
            status = "validated"
        else:
            status = "candidate"
            if held["criteria_improved"] == held["criteria_regressed"] == 0:
                limitations.append("Held-out criteria are at parity with the baseline.")
            if held["task_success"]["with"] < held["planned_cases"]:
                limitations.append("Held-out cases still fail. Any new repair needs fresh held-out evidence.")
            if dev["task_success"]["with"] < dev["planned_cases"]:
                limitations.append("Required development criteria remain unmet after the repair budget.")
    recommendation = "create" if status == "validated" else "undecided"
    if existing and held and status != "inconclusive":
        delta = held["existing_comparison"]
        improves_existing = (
            delta["required_regressions"] == 0 and delta["criteria_improved"] > delta["criteria_regressed"]
        )
        if not improves_existing:
            if status == "validated":
                status = "candidate"
            limitations.append("Held-out trials did not establish an improvement over the existing Skill.")
            recommendation = "undecided"
        if status == "validated":
            recommendation = "extend"
        elif (
            existing["coverage"] == "full" and not contract["issues"]
            and all(summary["task_success"]["existing"] == summary["planned_cases"] for summary in (dev, held))
        ):
            recommendation = "reuse"
    unresolved = failures_for_repair(trials, suite, run_dir, attempt_dir, contract["issues"])
    failure_review = None
    if unresolved and status != "inconclusive":
        try:
            snapshot(attempt_dir, "failure-review", lambda: review_failures(
                judge, unresolved, suite, best["ir"], best["files"]["SKILL.md"],
            ))
            failure_review = (attempt_dir / "failure-review.json").relative_to(run_dir).as_posix()
        except DistilError as exc:
            limitations.append(f"Failure review was incomplete: {exc}")
    write_json(run_dir / "blind-review.json", blind_packet(run_dir, attempt_dir, suite, trials))
    artifact = {
        "skill_dir": (attempt_dir / name).relative_to(run_dir).as_posix(),
        "archive": (attempt_dir / f"{name}.skill").relative_to(run_dir).as_posix(),
        "archive_sha256": sha((attempt_dir / f"{name}.skill").read_bytes()),
        **selected,
    }
    verify_archive(run_dir / artifact["archive"], name, best["files"])
    return finish(
        run_dir, planned, corpus, status=status, ir=best["ir"], limitations=limitations,
        development=dev, holdout=held, artifact=artifact, attempts=attempts, seeded_from=seed.get("origin"),
        failure_review=failure_review,
        existing_skill=reference, recommendation=recommendation,
        validation_scope={
            "archive_integrity": "verified",
            "skill_delivery": "inline_bundle",
            "observed_output": "three_agent_answers_per_case" if existing else "paired_agent_answers",
            "native_skill_invocation": "outside_benchmark",
            "target_environment_effects": "outside_benchmark",
            "image_fixture_cases": sum(any(f["image"] for f in case["fixtures"]) for case in suite["cases"]),
            "scored_pairs": sum(row["status"] == "scored" for row in trials),
            "skills_compared": ["without", "existing", "with"] if existing else ["without", "with"],
            "benchmark_contract": "benchmark-contract.json" if independent_reviews else None,
            "benchmark_contract_issues": len(contract["issues"]),
            "source_grounding": (attempt_dir / "distillation.json").relative_to(run_dir).as_posix()
            if independent_reviews else None,
        },
        trials=[(attempt_dir / "trials" / f"{row['case_id']}.json").relative_to(run_dir).as_posix() for row in trials],
    )


def verify_archive(archive, name, files):
    expected = {f"{name}/{relative}": content.encode("utf-8") for relative, content in files.items()}
    try:
        with ZipFile(archive) as package:
            if sorted(package.namelist()) == sorted(expected) and all(
                package.read(member) == content for member, content in expected.items()
            ):
                return
    except BadZipFile:
        pass
    raise DistilError(f"The packaged Skill differs from the evaluated content: {archive}")


def finish(run_dir, planned, corpus, *, status, ir, limitations, **results):
    limits = list(limitations)
    if results.get("validation_scope"):
        suite = read_json(run_dir / "benchmark.json")["suite"]
        limits.append("Each scored case used one response per condition under the same frozen task and inputs.")
        if not any(fixture["image"] for case in suite["cases"] for fixture in case["fixtures"]):
            limits.append("Tasks used text or structured materials. Image perception needs image fixtures.")
        if not any(case["checks"] for case in suite["cases"]):
            limits.append("Task success is based on independent model judgments of the stated criteria.")
    unresolved = sum(row["disposition"] == "unresolved" for row in ir["decisions"])
    if unresolved:
        limits.append(f"{unresolved} decision branches need further evidence before inclusion.")
    result = {
        "name": planned["plan"]["name"], "status": status, "outcome": ir["outcome"],
        "web_searches": planned["receipt"]["web_searches"],
        "teachers_read": sum(row["kind"] == "teacher" for row in corpus["sources"]),
        "teachers_selected": sum(row["status"] == "selected" for row in ir["teachers"]),
        "context_sources": sum(row["kind"] == "context" for row in corpus["sources"]),
        "history_sources": sum(row["kind"] == "history" for row in corpus["sources"]),
        "new_capabilities": [row["trigger"] for row in active_decisions(ir)],
        "limitations": list(dict.fromkeys(limits)),
        "source_gaps": corpus["gaps"], "human_reviews": 0, "external_reviews": 0,
        **results,
    }
    if (run_dir / "skill-discovery.json").is_file():
        result["skill_discovery"] = "skill-discovery.json"
    lines = [f"# {result['name']}", "", f"Status **{status}**", "", result["outcome"], ""]
    lines.append(
        f"Read {result['teachers_read']} teachers and selected {result['teachers_selected']}. "
        f"Context sources {result['context_sources']}. History sources {result['history_sources']}."
    )
    if results.get("artifact"):
        archive = results["artifact"]["archive"]
        lines.extend(["", f"[Download Skill]({archive})"])
    if "skill_discovery" in result:
        lines.extend(["", "[Existing Skill search and coverage review](skill-discovery.json)"])
    reference = result.get("existing_skill")
    if reference:
        target = reference["locator"]
        label = reference.get("name", reference["id"])
        source = f"[{label}]({target})" if target.startswith("https://") else f"`{target}`"
        lines.append(f"Existing Skill {source}. Coverage {reference['coverage']}. {reference['reason']}")
        if reference["dependencies"]:
            lines.append("Dependencies " + ", ".join(reference["dependencies"]) + ".")
    messages = {
        "reuse": "Recommendation **reuse the existing Skill**.",
        "extend": "Recommendation **use the distilled extension** for the evaluated tasks.",
        "create": "Recommendation **use the new Skill** for the evaluated tasks.",
        "undecided": "The trials did not establish a Skill recommendation.",
    }
    if result.get("recommendation"):
        lines.append(messages[result["recommendation"]])
    if result["new_capabilities"]:
        lines.extend(["", "## Added decisions", ""])
        lines.extend(f"- {item}" for item in result["new_capabilities"])
    scope = result.get("validation_scope")
    if scope:
        lines.extend([
            "", "## Validation scope", "",
            f"Scored {scope['scored_pairs']} cases with {len(scope.get('skills_compared', ('without', 'with')))} answers per case.",
            f"Image fixtures were used in {scope['image_fixture_cases']} cases.",
            "Native Skill invocation and target-environment effects are outside this benchmark.",
        ])
        if scope["archive_integrity"] == "verified":
            lines.append("Archive contents verified.")
        if reference:
            lines.append("Existing Skill files were supplied as text. Its scripts and dependencies were reviewed without execution.")
        if scope["benchmark_contract"]:
            lines.append(
                f"Benchmark contract findings {scope['benchmark_contract_issues']}. "
                f"[Contract review]({scope['benchmark_contract']})"
            )
    for split in ("development", "holdout"):
        summary = result.get(split)
        if summary:
            end = f"with distilled Skill {summary['task_success']['with']}."
            if "existing" in summary["task_success"]:
                end = f"with existing Skill {summary['task_success']['existing']}, {end}"
            elif result.get("evaluation_mode") == "existing_only":
                end = f"with existing Skill {summary['task_success']['with']}."
            lines.extend([
                "", f"## {split.title()}", "",
                f"Scored {summary['scored_cases']}/{summary['planned_cases']} cases. "
                f"Task success without Skill {summary['task_success']['without']}, "
                f"{end}",
                f"Improved criteria {summary['criteria_improved']}. "
                f"Regressed criteria {summary['criteria_regressed']}.",
                f"Deterministic checks {summary['deterministic_checks']}.",
            ])
            if "existing_comparison" in summary:
                delta = summary["existing_comparison"]
                lines.append(f"Against the existing Skill, the distilled Skill improved {delta['criteria_improved']} "
                             f"criteria and regressed on {delta['criteria_regressed']}.")
    if result["limitations"]:
        lines.extend(["", "## Limits", "", *(f"- {item}" for item in result["limitations"])])
    write_text(run_dir / "RESULT.md", "\n".join(lines) + "\n")
    write_json(run_dir / "result.json", result)
    return result


def record_reviews(run_dir, file):
    raw = read_json(file)
    rows = raw.get("reviews") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        raise DistilError("A review file needs a nonempty reviews array.")
    with exclusive(run_dir / ".lock"):
        packet = read_json(run_dir / "blind-review.json")
        result = read_json(run_dir / "result.json")
        cases = {row["case_id"]: row for row in packet["cases"]}
        trials = {row["case_id"]: row for row in (read_json(run_dir / path) for path in result["trials"])}
        path = run_dir / "independent-reviews.json"
        reviews = read_json(path)["reviews"] if path.is_file() else []
        for row in rows:
            if not isinstance(row, dict):
                raise DistilError("Review entries must be objects.")
            case = cases.get(row.get("case_id"))
            source = row.get("source")
            preference = row.get("preferred")
            evidence = row.get("evidence")
            reviewer = row.get("reviewer")
            if (
                not case or source not in {"human", "external"} or preference not in {"left", "right", "tie"}
                or not isinstance(evidence, str) or not evidence.strip()
                or not isinstance(reviewer, str) or not reviewer.strip()
                or any(row.get(f"{side}_sha256") != case[side]["sha256"] for side in ("left", "right"))
            ):
                raise DistilError("Review needs a case, source, reviewer, preference, reason and the exact two answer hashes.")
            trial = trials[case["case_id"]]
            row = {**row, "variant_preference": trial.get(preference, "tie")}
            identity = ("case_id", "reviewer", "source")
            reviews = [previous for previous in reviews if any(previous[key] != row[key] for key in identity)]
            reviews.append(row)
        tally = {
            source: {side: sum(row["source"] == source and row["variant_preference"] == side for row in reviews)
                     for side in ("without", "with", "tie")}
            for source in ("human", "external")
        }
        write_json(path, {"reviews": reviews, "preference": tally})
        result["human_reviews"] = sum(tally["human"].values())
        result["external_reviews"] = sum(tally["external"].values())
        result["independent_preferences"] = tally
        for source in ("human", "external"):
            if tally[source]["with"] != tally[source]["without"]:
                preferred = max(("with", "without"), key=tally[source].get)
                result["independent_preference"] = {"source": source, "preferred": preferred}
                break
        else:
            result["independent_preference"] = None
        write_json(run_dir / "result.json", result)
    return tally


def self_distill(project, output_dir, results, runner):
    inputs = []
    paths = [
        project / "README.md", *sorted((project / "distil_tool").glob("*.py")),
        *sorted((project / "skills" / "distil-tool").rglob("*.md")),
        *sorted((project / "benchmarks").glob("*.json")),
        *sorted((project / "docs").glob("DOGFOOD.md")),
        *sorted((project / "tests").glob("test_*.py")),
    ]
    for path in paths:
        if path.is_file():
            source = path.read_text(encoding="utf-8-sig")
            inputs.append({"locator": path.relative_to(project).as_posix(), "sha256": sha(source), "text": source[:24000]})
    for root in results:
        record = read_json(root / "result.json")
        attempt_dirs = sorted((root / "attempts").glob("*"))
        trials = []
        for attempt in attempt_dirs:
            trials.extend(
                {"attempt": attempt.name, **read_json(path)} for path in sorted((attempt / "trials").glob("*.json"))
            )
        inputs.append({
            "locator": f"{root.name}/result.json and trial receipts",
            "evidence": record, "trials": trials,
        })
    if not inputs:
        raise DistilError("No Distil-Tool source or benchmark evidence was found.")
    report, _ = runner.run(
        f"""Audit Distil-Tool as a teacher for capability distillation. The only deliverable is one Markdown report.
Inspect the supplied implementation, Skill, benchmark cases, actual metrics and failed trials.
Write in Chinese. Separate EVIDENCE, INFERENCE, and UNKNOWN. Cite supplied locators and concrete observed failures.
Identify which capabilities are implemented, where their evidence ends, which changes are warranted, and the
smallest independent experiment that could disprove each major recommendation. Do not call tools or edit files.

{json_text(inputs)}"""
    )
    # The audit runner has read-only permissions. The sole engine write is this report.
    report = re.sub(r"\A[\x60]{3}markdown\s*|\s*[\x60]{3}\Z", "", report, flags=re.I).strip()
    path = output_dir / "SELF_DISTILLATION_REPORT.md"
    write_text(path, report + "\n")
    return path
