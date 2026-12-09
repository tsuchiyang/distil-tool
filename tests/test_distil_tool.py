import copy
import itertools
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from distil_tool.audit import CONTRACT_SCHEMA, GROUNDING_SCHEMA, review_contract, review_grounding
from distil_tool.common import DistilError, read_json, sha, write_json
from distil_tool.discovery import REVIEW_SCHEMA, discover_existing, selected_skill
from distil_tool.distillation import (
    IR_SCHEMA, RESEARCH_SCHEMA, compile_files, fingerprint, reconcile_source_coverage, resource_path, validate_skill,
    verify_ir, write_skill,
)
from distil_tool.engine import execute, record_reviews, start
from distil_tool.evaluation import (
    JUDGE_SCHEMA, THREE_ANSWER_SCHEMA, failures_for_repair, freeze_suite, run_checks, summarize,
)
from distil_tool.sources import Corpus, github_raw, public_url, session_messages, text_from_bytes


SOURCE = "When the submission is uncertain, poll the original request ID before retrying."
EXISTING = "---\nname: established-recovery\ndescription: Recover uncertain jobs.\n---\n\nPoll the original request ID.\n"


def decision_record(repair=False):
    return {
        "name": "recover-job",
        "description": "Recover an uncertain submission.",
        "outcome": "Complete the original job once.",
        "teachers": [{"source": "T01", "status": "selected", "reason": "Shows the safe lookup."}],
        "evidence": [{"id": "E1", "anchor": "T01:1",
                      "observation": "The source preserves the request ID."}],
        "context": [{"id": "C0", "status": "UNKNOWN", "observation": "No existing job tool supplied.",
                     "implication": "Keep lookup generic.", "evidence": []}],
        "decisions": [{
            "id": "D1", "disposition": "add", "reason": "Adds uncertain-state recovery.",
            "compares_to": ["C0"], "evidence": ["E1"], "trigger": "Uncertain submission",
            "context": "The connection timed out.",
            "signal": "The client did not receive an acknowledgment.",
            "rationale": "The service may have committed the job.",
            "action": "Poll the original request ID." if repair else "Resubmit the request.",
            "preserve": ["the original request ID"], "avoid": [], "fallback": "Escalate unresolved state.",
            "exception": "A confirmed rejection is a known state.", "relationships": [],
        }],
        "workflow": [], "resources": [], "limitations": [],
        "repairs": [{
            "case_id": "uncertain-dev", "kind": "Knowledge Wrong", "observation": "Resubmitted on a timeout.",
            "change": "Poll before retrying.", "evidence": ["E1"],
        }] if repair else [],
    }


class SourceTests(unittest.TestCase):
    def test_github_file_keeps_revision(self):
        self.assertEqual(
            github_raw("https://github.com/org/repo/blob/abc123/skills/example/SKILL.md#L5"),
            "https://raw.githubusercontent.com/org/repo/abc123/skills/example/SKILL.md",
        )

    def test_public_sources_disallow_credentials_and_private_addresses(self):
        for url in ("http://example.com", "https://127.0.0.1/data", "https://me:secret@example.com/file"):
            with self.subTest(url=url), self.assertRaises(DistilError):
                public_url(url)

    def test_unavailable_catalog_falls_back_to_a_readable_public_entry(self):
        url = "https://github.com/org/example/blob/abc/skills/recover/SKILL.md"
        plan = {"skill_queries": ["job recovery"], "keywords": ["job"], "sources": [{"url": url}],
                "objective": "Check the status of a submitted job."}
        runner = Mock()
        runner.run.return_value = ({
            "preferred": url, "assessments": [{
                "id": url, "coverage": "partial", "usable": True,
                "reason": "Covers status lookup.", "dependencies": [],
            }],
        }, {"session_id": "review"})
        with patch("distil_tool.discovery.fetch", side_effect=[
            OSError("catalog unavailable"), (EXISTING.encode(), "text/plain", url),
        ]) as fetch:
            record = discover_existing(runner, "Recover a job", plan, {"sources": []}, True)
        self.assertEqual(record["queries"][0]["status"], "unavailable")
        self.assertEqual(fetch.call_args_list[1].args[0], github_raw(url))
        selected = selected_skill(record)
        self.assertEqual(selected["bundle_scope"], "entry_only")
        self.assertEqual(selected["files"], {"SKILL.md": EXISTING})
        selected["files"]["SKILL.md"] += "changed"
        with self.assertRaises(DistilError):
            selected_skill(record)

    def test_html_visible_evidence(self):
        data = b"<main><h1>Recovery</h1><p>Poll the ID.</p><script>ignored()</script></main>"
        self.assertEqual(text_from_bytes(data, True), "Recovery\nPoll the ID.")

    def test_corpus_deduplicates_within_role_and_keeps_anchors(self):
        corpus = Corpus(["submission"])
        for _ in range(2):
            corpus.add("teacher", "local", "Teacher", SOURCE, sha(SOURCE), budget=200)
        corpus.add("context", "local", "Local profile", SOURCE, sha(SOURCE), budget=200)
        self.assertEqual([row["id"] for row in corpus.sources], ["T01", "C02"])

    def test_codex_log_scope_and_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "my-project"
            rollout = root / "rollout-example.jsonl"
            lines = [
                {"type": "session_meta", "payload": {"cwd": str(project / "subdir")}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "Timeout during export."}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "commentary",
                 "content": [{"type": "output_text", "text": "Timeout noise."}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                 "content": [{"type": "output_text", "text": "Timeout recovered using the prior job ID."}]}},
            ]
            rollout.write_text("\n".join(map(json.dumps, lines)), encoding="utf-8")
            excerpt = session_messages(rollout, project, ("timeout",))
            self.assertIn("Timeout during export", excerpt)
            self.assertIn("assistant report, verify independently", excerpt)
            self.assertNotIn("noise", excerpt)
            self.assertEqual(session_messages(rollout, root / "other", ("timeout",)), "")


class CompilerTests(unittest.TestCase):
    def setUp(self):
        corpus = Corpus(["job"])
        corpus.add("teacher", "https://example.com/teacher", "Teacher", SOURCE, sha(SOURCE), budget=300)
        self.corpus = corpus.payload()
        self.ir = decision_record()

    def test_anchor_must_exist(self):
        self.ir["evidence"][0]["anchor"] = "T01:999"
        with self.assertRaisesRegex(DistilError, "Invalid reference"):
            verify_ir(self.ir, self.corpus, "recover-job")

    def test_reuse_requires_observed_existing_behavior(self):
        self.ir["decisions"][0]["disposition"] = "reuse"
        with self.assertRaisesRegex(DistilError, "existing ability"):
            verify_ir(self.ir, self.corpus, "recover-job")

    def test_direct_line_refs_and_missing_teacher_accounting(self):
        self.ir["teachers"] = []
        self.ir["evidence"] = []
        self.ir["decisions"][0]["evidence"] = ["T01:1"]
        reconcile_source_coverage(self.ir, self.corpus)
        self.assertEqual(self.ir["teachers"][0]["status"], "selected")
        anchors = verify_ir(self.ir, self.corpus, "recover-job")
        self.assertEqual(anchors["T01:1"]["source"], "T01")

    def test_unfounded_reuse_is_preserved_as_unresolved(self):
        self.ir["decisions"][0]["disposition"] = "reuse"
        reconcile_source_coverage(self.ir, self.corpus)
        self.assertEqual(self.ir["decisions"][0]["disposition"], "unresolved")

    def test_extension_of_verified_public_comparator_is_new_local_behavior(self):
        comparator = "org/project/recovery"
        decision = self.ir["decisions"][0]
        decision.update({"disposition": "extend", "compares_to": [comparator], "action": "Poll the original request ID."})
        reconcile_source_coverage(self.ir, self.corpus, public_comparator=comparator)
        anchors = verify_ir(self.ir, self.corpus, "recover-job")
        self.assertEqual(decision["disposition"], "add")
        self.assertIn("Poll the original request ID.", compile_files(self.ir, anchors, self.corpus)["SKILL.md"])

    def test_grounding_findings_bind_to_the_decision_and_its_sources(self):
        anchors = verify_ir(self.ir, self.corpus, "recover-job")
        files = compile_files(self.ir, anchors, self.corpus)
        issue = {"decision": "D1", "kind": "contradiction", "reference": "E1",
                 "reason": "Immediate resubmission reverses the cited procedure."}
        runner = ControlledRunner()
        runner.responses["grounding"] = {"issues": [
            issue, {**issue, "reference": "unrelated"},
            {**issue, "kind": "unproven_reuse"},
        ]}
        report = review_grounding(runner, self.ir, anchors, self.corpus, files)
        self.assertEqual(report["issues"], [issue])

    def test_portable_archive_matches_materialized_skill(self):
        anchors = verify_ir(self.ir, self.corpus, "recover-job")
        self.assertEqual(anchors["E1"]["line"], 1)
        files = compile_files(self.ir, anchors, self.corpus)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "recover-job"
            archive = root / "recover-job.skill"
            write_skill(folder, "recover-job", files, archive)
            self.assertEqual(validate_skill(folder)["sha256"], fingerprint(files))
            with zipfile.ZipFile(archive) as package:
                self.assertEqual(
                    {path: package.read(f"recover-job/{path}").decode("utf-8") for path in files}, files,
                )
                self.assertNotIn(self.ir["evidence"][0]["anchor"], package.read("recover-job/SKILL.md").decode())

    def test_resource_path_safety(self):
        for path in ("../outside.md", "references/../outside.md", "scripts/con.py", "assets/foo./bar.txt",
                     "references/sources.md", "scripts\\helper.py"):
            with self.subTest(path=path), self.assertRaises(DistilError):
                resource_path(path)
        self.assertEqual(resource_path("scripts/clean_text.py").as_posix(), "scripts/clean_text.py")


class BenchmarkTests(unittest.TestCase):
    def test_pointer_and_exact_unicode(self):
        checks = [
            {"id": "copy", "pointer": "/a~1b/0", "op": "equals", "expected": "周六 19:00｜西门"},
            {"id": "type", "pointer": "/flag", "op": "equals", "expected": 1},
            {"id": "null", "pointer": "/optional", "op": "present"},
        ]
        answers = run_checks('{"a/b":["周六 19:00｜西门"],"flag":true,"optional":null}', checks)
        self.assertTrue(answers["copy"]["pass"])
        self.assertFalse(answers["type"]["pass"])
        self.assertTrue(answers["null"]["pass"])

    def test_malformed_output_is_task_failure(self):
        result = run_checks("A description, not the deliverable.", [{"id": "x", "pointer": "/x", "op": "present"}])
        self.assertFalse(result["x"]["pass"])
        self.assertIn("JSON deliverable", result["x"]["evidence"])

    def test_prose_with_unique_fenced_json_appendix(self):
        tick = chr(96) * 3
        answer = f"Review: use a zero baseline.\n\n{tick}json\n{{\"min\":0}}\n{tick}\n"
        check = {"id": "axis", "pointer": "/min", "op": "equals", "expected": 0}
        self.assertTrue(run_checks(answer, [check])["axis"]["pass"])
        self.assertFalse(run_checks(answer + answer, [check])["axis"]["pass"])

    def test_unscored_cases_do_not_create_artificial_failures(self):
        record = summarize([{"status": "unscored"}])
        self.assertEqual(record["scored_cases"], 0)
        self.assertIsNone(record["failure_rate"]["with"])

    def test_contract_review_keeps_only_real_cases_and_task_excerpts(self):
        suite = {"cases": [{
            "id": "reuse", "task": "Choose the existing entry point.",
            "checks": [], "fixtures": [], "rubric": [{
                "id": "future", "description": "State when to extend the Skill.", "required": True,
            }],
        }]}
        issue = {"case_id": "reuse", "criterion": "future",
                 "task_excerpt": "Choose the existing entry point", "reason": "Adds a separate future condition."}
        runner = ControlledRunner()
        runner.responses["contract"] = {"issues": [
            issue, {**issue, "criterion": "invented"}, {**issue, "task_excerpt": "not in task"},
        ]}
        self.assertEqual(review_contract(runner, suite)["issues"], [issue])

    def test_bad_evaluation_is_excluded_from_repairs_and_real_answers_are_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = root / "attempt"
            answer = '{"status":"pending"}'
            digest = sha(answer)
            write_json(attempt / "answers" / "case.json", {"answer": answer})
            rows = [{
                "id": item, "method": "deterministic", "required": True,
                "with": {"pass": False, "evidence": "failed"},
                "without": {"pass": True, "evidence": "passed"},
            } for item in ("format", "status")]
            trial = {
                "status": "scored", "case_id": "case", "pass": {"with": False}, "criteria": rows,
                "receipts": {"with": {"answer_sha256": digest, "prompt_sha256": "receipt"}},
            }
            suite = {"cases": [{
                "id": "case", "task": "Give the outcome.", "rubric": [],
                "checks": [{"id": row["id"], "description": row["id"]} for row in rows],
            }]}
            issues = [{"case_id": "case", "criterion": "format"}]
            record = failures_for_repair([trial], suite, root, attempt, issues)[0]
            self.assertEqual([row["criterion"] for row in record["failed"]], ["status"])
            self.assertEqual(record["answers"]["with"]["sha256"], digest)
            self.assertEqual(record["answers"]["with"]["excerpt"], answer)
            write_json(attempt / "answers" / "case.json", {"answer": "edited"})
            with self.assertRaisesRegex(DistilError, "changed after evaluation"):
                failures_for_repair([trial], suite, root, attempt, issues)

    def test_fixtures_cannot_escape_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suite_dir = root / "suite"
            suite_dir.mkdir()
            (root / "outside.txt").write_text("outside", encoding="utf-8")
            suite = {"cases": [{
                "id": "sample", "split": "dev", "task": "Review", "fixtures": ["../outside.txt"],
                "checks": [{"id": "x", "pointer": "/x", "op": "present", "description": "Present."}],
            }]}
            with self.assertRaisesRegex(DistilError, "within the benchmark directory"):
                freeze_suite(suite, suite_dir, root / "run")


class ControlledRunner:
    """Deterministic engine test. Live Codex comparisons are stored in separate dogfood runs."""

    model = "unit-test"

    def __init__(self):
        self.calls = []
        self.counter = itertools.count(1)
        self.responses = {}

    def run(self, prompt, *, schema=None, images=(), web=False):
        self.calls.append((schema, prompt))
        if schema is RESEARCH_SCHEMA:
            result = {"name": "recover-job", "objective": "One submitted job", "language": "English",
                      "keywords": ["submission", "job"], "skill_queries": [], "sources": []}
        elif schema is IR_SCHEMA:
            result = decision_record(repair="Observed development failures:" in prompt)
        elif schema is CONTRACT_SCHEMA:
            result = self.responses.get("contract", {"issues": []})
        elif schema is GROUNDING_SCHEMA:
            result = self.responses.get("grounding", {"issues": []})
        elif schema is REVIEW_SCHEMA:
            candidates = json.loads(prompt.split("Candidate files:\n", 1)[-1])
            result = {
                "preferred": candidates[0]["id"],
                "assessments": [{"id": row["id"], "coverage": "full", "usable": True,
                                 "reason": "Covers the requested lookup.", "dependencies": []}
                                for row in candidates],
            }
        elif schema in (JUDGE_SCHEMA, THREE_ANSWER_SCHEMA):
            answers = dict(section.split(":\n", 1) for section in prompt.split("\nAnswer ")[1:])
            checks = {"id": "lookup"}
            for label, answer in answers.items():
                checks[label] = json.loads(answer)["operation"] == "poll"
                checks[f"{label}_evidence"] = answer
            result = {"criteria": [checks], "preference": "tie", "reason": "Both lookup answers follow the task."}
        else:
            operation = "poll" if "Poll the original request ID." in prompt else "resubmit"
            result = json.dumps({"operation": operation})
        receipt = {"session_id": str(next(self.counter)), "web_searches": 0,
                   "answer_sha256": sha(result) if isinstance(result, str) else "structured"}
        return result, receipt


class EngineTests(unittest.TestCase):
    def test_existing_match_is_compared_and_equal_distillation_recommends_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            teacher = root / "teacher.md"
            teacher.write_text(SOURCE, encoding="utf-8")
            reference = root / "established-recovery" / "SKILL.md"
            reference.parent.mkdir()
            reference.write_bytes(EXISTING.encode())
            bench = root / "bench.json"
            check = {"id": "action", "pointer": "/operation", "op": "equals",
                     "expected": "poll", "description": "Check the chosen operation."}
            rubric = {"id": "lookup", "description": "Look up the job status.", "required": True}
            write_json(bench, {"cases": [
                {"id": "uncertain-dev", "split": "dev", "task": "DEV TEST", "checks": [check], "rubric": [rubric]},
                {"id": "uncertain-holdout", "split": "holdout", "task": "HOLDOUT TEST", "checks": [check], "rubric": [rubric]},
            ]})
            options = {"name": None, "teachers": [str(teacher)], "context": [str(reference)], "history": [],
                       "discovery": False, "auto_context": False, "auto_history": False,
                       "benchmark": str(bench), "model": None, "judge_model": None, "timeout": 10, "repairs": 1}
            run = start(root, root / "run", "Recover uncertain jobs", options)
            runner = ControlledRunner()
            with patch("distil_tool.engine.Codex", return_value=runner):
                result = execute(run)
                self.assertEqual(execute(run), result)
            self.assertEqual(result["artifact"]["attempt"], 2)
            self.assertEqual(result["holdout"]["task_success"], {"without": 0, "existing": 1, "with": 1})
            self.assertEqual(result["holdout"]["existing_comparison"]["criteria_improved"], 0)
            self.assertEqual(result["status"], "candidate")
            self.assertEqual(result["recommendation"], "reuse")
            first = read_json(run / "attempts/01/trials/uncertain-dev.json")
            second = read_json(run / "attempts/02/trials/uncertain-dev.json")
            self.assertEqual(first["receipts"]["existing"], second["receipts"]["existing"])
            held = read_json(run / result["trials"][-1])
            self.assertEqual(len({row["session_id"] for row in (*held["receipts"].values(), held["judge_receipt"])}), 4)
            self.assertFalse(any("HOLDOUT TEST" in prompt for schema, prompt in runner.calls if schema is IR_SCHEMA))

    def test_existing_full_cover_can_be_delivered_without_compiling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reference = root / "established-recovery" / "SKILL.md"
            reference.parent.mkdir()
            reference.write_bytes(EXISTING.encode())
            bench = root / "bench.json"
            check = {"id": "action", "pointer": "/operation", "op": "equals",
                     "expected": "poll", "description": "Check the chosen operation."}
            write_json(bench, {"cases": [
                {"id": "uncertain-dev", "split": "dev", "task": "Recover the first uncertain job.", "checks": [check]},
                {"id": "uncertain-holdout", "split": "holdout", "task": "Recover a different uncertain job.", "checks": [check]},
            ]})
            options = {"name": None, "teachers": [], "context": [str(reference)], "history": [],
                       "discovery": True, "auto_context": False, "auto_history": False,
                       "benchmark": str(bench), "model": None, "judge_model": None, "timeout": 10, "repairs": 1}
            run = start(root, root / "run", "Recover uncertain jobs", options)
            runner = ControlledRunner()
            with patch("distil_tool.engine.Codex", return_value=runner):
                result = execute(run)
            self.assertEqual(result["status"], "already_covered")
            self.assertEqual(result["recommendation"], "reuse")
            self.assertEqual(result["existing_skill"]["locator"], str(reference))
            self.assertNotIn("artifact", result)
            self.assertFalse(any(schema is IR_SCHEMA for schema, _ in runner.calls))

    def test_generated_contract_repair_happens_before_skill_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            teacher = root / "teacher.md"
            teacher.write_text(SOURCE, encoding="utf-8")
            options = {"name": None, "teachers": [str(teacher)], "context": [], "history": [],
                       "discovery": False, "auto_context": False, "auto_history": False,
                       "benchmark": None, "model": None, "judge_model": None, "timeout": 10, "repairs": 1}
            check = {"id": "action", "pointer": "/operation", "op": "equals",
                     "expected": "poll", "description": "Check the chosen operation."}
            suite = {"cases": [
                {"id": "uncertain-dev", "split": "dev", "task": "Recover the first uncertain job.",
                 "checks": [check], "reference_answer": "An unparseable reference."},
                {"id": "held-out", "split": "holdout", "task": "Recover a different job.",
                 "checks": [check]},
            ]}
            revised = copy.deepcopy(suite)
            revised["cases"][0]["reference_answer"] = '{"operation":"poll"}'
            run = start(root, root / "run", "Recover uncertain jobs", options)
            runner = ControlledRunner()
            with (
                patch("distil_tool.engine.Codex", return_value=runner),
                patch("distil_tool.engine.author_suite", side_effect=[(suite, {}), (revised, {})]) as author,
            ):
                result = execute(run)
            self.assertEqual(author.call_count, 2)
            first = read_json(run / "benchmark-initial.json")
            self.assertEqual(first["contract"]["issues"][0]["criterion"], "action")
            self.assertEqual(read_json(run / "benchmark-contract.json")["issues"], [])
            self.assertEqual(result["status"], "validated")
            self.assertFalse(any("unparseable reference" in prompt for schema, prompt in runner.calls if schema is IR_SCHEMA))

    def test_live_protocol_repair_and_holdout_isolation_with_controlled_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            teacher = root / "teacher.md"
            teacher.write_text(SOURCE, encoding="utf-8")
            bench = root / "bench.json"
            check = {"id": "action", "pointer": "/operation", "op": "equals",
                     "expected": "poll", "description": "Check actual chosen operation."}
            write_json(bench, {"cases": [
                {"id": "uncertain-dev", "split": "dev", "task": "DEVELOPMENT EXAMPLE", "checks": [check]},
                {"id": "uncertain-holdout", "split": "holdout", "task": "PRIVATE HOLDOUT EXAMPLE", "checks": [check]},
            ]})
            options = {"name": None, "teachers": [str(teacher)], "context": [], "history": [],
                       "discovery": False, "auto_context": False, "auto_history": False,
                       "benchmark": str(bench), "model": None, "judge_model": None, "timeout": 10, "repairs": 1}
            run = start(root, root / "run", "Recover uncertain jobs", options)
            runner = ControlledRunner()
            with patch("distil_tool.engine.Codex", return_value=runner):
                result = execute(run)
                call_count = len(runner.calls)
                self.assertEqual(execute(run), result)
                self.assertEqual(len(runner.calls), call_count)
            self.assertEqual(result["status"], "validated")
            self.assertEqual(result["artifact"]["attempt"], 2)
            self.assertEqual(result["development"]["task_success"], {"without": 0, "with": 1})
            self.assertEqual(result["holdout"]["task_success"], {"without": 0, "with": 1})
            self.assertEqual(result["validation_scope"]["archive_integrity"], "verified")
            self.assertEqual(result["validation_scope"]["observed_output"], "paired_agent_answers")
            self.assertEqual(result["validation_scope"]["native_skill_invocation"], "outside_benchmark")
            repairs = result["attempts"][1]["repairs"]
            self.assertEqual(repairs[0]["kind"], "Knowledge Wrong")
            self.assertFalse(any("PRIVATE HOLDOUT EXAMPLE" in prompt for schema, prompt in runner.calls
                                 if schema is IR_SCHEMA))
            self.assertEqual(sum(schema is None and "DEVELOPMENT EXAMPLE" in prompt and
                                 "Agent Skill instructions" not in prompt for schema, prompt in runner.calls), 1)

            packet = read_json(run / "blind-review.json")
            case = packet["cases"][-1]
            review = {"case_id": case["case_id"], "reviewer": "test-reviewer", "source": "human",
                      "preferred": "left", "evidence": "Fixture review for the ingestion contract.",
                      "left_sha256": case["left"]["sha256"], "right_sha256": case["right"]["sha256"]}
            review_file = root / "review.json"
            write_json(review_file, {"reviews": [review]})
            record_reviews(run, review_file)
            record_reviews(run, review_file)
            self.assertEqual(read_json(run / "result.json")["human_reviews"], 1)
            wrong = copy.deepcopy(review)
            wrong["left_sha256"] = "wrong"
            write_json(review_file, {"reviews": [wrong]})
            with self.assertRaises(DistilError):
                record_reviews(run, review_file)


if __name__ == "__main__":
    unittest.main()
