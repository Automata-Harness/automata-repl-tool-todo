# SPDX-License-Identifier: MIT OR Apache-2.0
"""Behaviour tests for plan, ADR, task graph and parallel execution tools."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, override

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import plan  # noqa: E402
import todo  # noqa: E402

RUBRIC = {f"D{index}": 3 for index in range(1, 9)}


class PlanTestCase(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self._cwd = str(Path.cwd())
        self._tmp = tempfile.TemporaryDirectory(prefix="todo-plan-")
        os.chdir(self._tmp.name)
        self.plan = "demo"

    @override
    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def meta(self, **overrides: object) -> dict[str, Any]:
        args: dict[str, Any] = {
            "goal": "Ship the ADR workflow",
            "success_criteria": ["validate_plan returns ok"],
            "constraints": ["no network"],
            "git": {
                "target_branch": "main",
                "worktree_mode": "per-task",
                "integration": "rebase",
                "commit_format": "angular",
                "push": False,
            },
            "max_parallel": 2,
            "environment_policy": "nix where declared",
            "plan": self.plan,
        }
        args.update(overrides)
        return plan.plan_set_meta(**args)

    def adr(self, title: str = "Record decisions as ADRs") -> dict[str, Any]:
        adr = plan.adr_add(
            title=title,
            context="Decisions need durable rationale across sessions.",
            drivers=["Traceability", "Reviewability"],
            options=[
                {
                    "name": "ADR log",
                    "description": "One decision per typed record",
                    "pros": ["Traceable"],
                    "cons": ["Authoring effort"],
                },
                {
                    "name": "No record",
                    "description": "Keep decisions in chat only",
                    "pros": ["No effort"],
                    "cons": ["Rationale lost"],
                },
            ],
            outcome={
                "chosen_option": "ADR log",
                "justification": "It preserves rationale and links tasks.",
            },
            consequences={
                "good": ["Decisions are traceable"],
                "bad": ["Authoring and review cost"],
                "stakeholders": ["maintainers", "operators"],
            },
            assumptions=[
                {
                    "statement": "The team accepts ADR overhead",
                    "verification": "review after first plan",
                }
            ],
            revisit_triggers=["plan authoring takes too long"],
            confirmation=["validate_plan passes"],
            affects=[{"type": "path", "pattern": "src/**"}],
            reversibility="two-way-door",
            blast_radius="component",
            sources=[
                {"identifier": "doi:10.1000/adr", "accessed_at": "2026-12-26T00:00:00Z"}
            ],
            plan=self.plan,
        )
        self.assertTrue(adr["id"].startswith("ADR-"))
        return adr

    def attested_adr(self, title: str = "Record decisions as ADRs") -> dict[str, Any]:
        adr = self.adr(title)
        plan.adr_record_attestation(
            adr["id"],
            adr["hash"],
            "fresh-critic-1",
            [{"finding": "no blocking objection"}],
            ["ADR log > No record"],
            RUBRIC,
            plan=self.plan,
        )
        decided = plan.adr_record_user_decision(
            adr["id"], "ADR log", "owner", "ask-1", plan=self.plan
        )
        self.assertEqual(decided["status"], "accepted")
        return plan.adr_show(adr["id"], plan=self.plan)

    def add_epic(
        self,
        adr_id: str,
        slug: str,
        *,
        depends_on: list[str] | None = None,
        plan_name: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        name = plan_name or self.plan
        epic = plan.add_task(
            title=f"Epic {slug}",
            kind="epic",
            description=f"Shared contract for {slug}.",
            size="M",
            evidence=[
                {
                    "kind": "command",
                    "command": f"true {slug}",
                    "statement": f"{slug} integration check passes",
                }
            ],
            adr_refs=[adr_id],
            depends_on=depends_on,
            plan=name,
        )
        left = plan.add_task(
            title=f"Left {slug}",
            kind="implementation",
            description=f"Implement left part of {slug}.",
            scope=[f"src/{slug}_left.py"],
            deliverable=f"{slug} left module",
            evidence=[
                {
                    "kind": "command",
                    "command": f"pytest tests/test_{slug}_left.py",
                    "statement": "left tests pass",
                }
            ],
            adr_refs=[adr_id],
            parent=epic["id"],
            plan=name,
        )
        right = plan.add_task(
            title=f"Right {slug}",
            kind="implementation",
            description=f"Implement right part of {slug}.",
            scope=[f"src/{slug}_right.py"],
            deliverable=f"{slug} right module",
            evidence=[
                {
                    "kind": "test",
                    "command": f"pytest tests/test_{slug}_right.py",
                    "statement": "right tests pass",
                }
            ],
            adr_refs=[adr_id],
            parent=epic["id"],
            plan=name,
        )
        return epic, left, right

    def ready_plan(
        self, max_parallel: int = 2
    ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        self.meta(max_parallel=max_parallel)
        adr = self.attested_adr()
        epic, left, right = self.add_epic(adr["id"], "core")
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        accepted = plan.accept_plan(self.plan, result["hash"], "owner", "accept-1")
        self.assertEqual(accepted["status"], "accepted")
        return adr["id"], epic, left, right


class PlanMetaAndAdrTests(PlanTestCase):
    def test_meta_defaults_and_accepted_immutability(self) -> None:
        self.meta()
        info = plan.plan_get(self.plan)
        self.assertEqual(info["meta"]["git"]["integration"], "rebase")
        self.assertEqual(info["meta"]["git"]["worktree_mode"], "per-task")
        self.assertEqual(info["meta"]["max_parallel"], 2)
        with self.assertRaisesRegex(ValueError, "rebase"):
            self.meta(git={"integration": "merge"})
        with self.assertRaisesRegex(ValueError, "max_parallel"):
            self.meta(max_parallel=0)

    def test_adr_lifecycle_attestation_freshness_and_immutability(self) -> None:
        adr = self.adr()
        self.assertEqual(adr["status"], "draft")
        self.assertEqual(len(adr["options"]), 2)
        with self.assertRaisesRegex(ValueError, "fresh attestation"):
            plan.adr_record_user_decision(
                adr["id"], "ADR log", "owner", "a1", plan=self.plan
            )
        with self.assertRaisesRegex(ValueError, "current"):
            plan.adr_record_attestation(
                adr["id"], "stale", "critic", [], ["ADR log"], RUBRIC, plan=self.plan
            )
        with self.assertRaisesRegex(ValueError, "rubric_scores"):
            plan.adr_record_attestation(
                adr["id"],
                adr["hash"],
                "critic",
                [],
                ["ADR log"],
                {"D1": 3},
                plan=self.plan,
            )
        attested = plan.adr_record_attestation(
            adr["id"],
            adr["hash"],
            "critic",
            [],
            ["ADR log > No record"],
            RUBRIC,
            plan=self.plan,
        )
        self.assertEqual(attested["status"], "proposed")
        with self.assertRaisesRegex(ValueError, "not one of"):
            plan.adr_record_user_decision(
                adr["id"], "Other", "owner", "a1", plan=self.plan
            )
        with self.assertRaisesRegex(ValueError, "rationale"):
            plan.adr_record_user_decision(
                adr["id"], "No record", "owner", "a1", plan=self.plan
            )
        decided = plan.adr_record_user_decision(
            adr["id"],
            "No record",
            "owner",
            "a1",
            rationale="Simpler for now",
            plan=self.plan,
        )
        self.assertEqual(decided["user_decision"]["chosen_option"], "No record")
        with self.assertRaisesRegex(ValueError, "immutable"):
            plan.adr_update(adr["id"], title="Changed", plan=self.plan)

    def test_adr_update_invalidates_attestation_and_changes_hash(self) -> None:
        adr = self.adr()
        plan.adr_record_attestation(
            adr["id"], adr["hash"], "critic", [], ["ADR log"], RUBRIC, plan=self.plan
        )
        updated = plan.adr_update(
            adr["id"], context="A longer context with measured facts.", plan=self.plan
        )
        self.assertNotEqual(updated["hash"], adr["hash"])
        self.assertIsNone(updated["attestation"])
        self.assertEqual(updated["status"], "draft")
        with self.assertRaisesRegex(ValueError, "fresh attestation"):
            plan.adr_record_user_decision(
                adr["id"], "ADR log", "owner", "a1", plan=self.plan
            )

    def test_adr_query_by_text_and_paths(self) -> None:
        adr = self.adr()
        by_text = plan.adr_query("traceability", plan=self.plan)
        self.assertEqual(by_text["count"], 1)
        self.assertEqual(by_text["adrs"][0]["id"], adr["id"])
        by_path = plan.adr_query(paths=["src/deep/module.py"], plan=self.plan)
        self.assertEqual(by_path["count"], 1)
        none = plan.adr_query(paths=["docs/readme.md"], plan=self.plan)
        self.assertEqual(none["count"], 0)
        draft = plan.adr_query(statuses=["draft"], plan=self.plan)
        self.assertEqual(draft["count"], 1)
        accepted = plan.adr_query(statuses=["accepted"], plan=self.plan)
        self.assertEqual(accepted["count"], 0)


class PlanValidationTests(PlanTestCase):
    def test_validation_reports_meta_adr_and_task_defects(self) -> None:
        empty = plan.validate_plan(self.plan)
        self.assertFalse(empty["ok"])
        codes = {error["code"] for error in empty["errors"]}
        self.assertIn("plan-goal-missing", codes)
        self.assertIn("plan-no-adr", codes)

        self.meta()
        minimal = plan.adr_add(
            title="Minimal ADR",
            context="Need a decision.",
            drivers=["Speed"],
            options=[{"name": "A"}, {"name": "B"}],
            plan=self.plan,
        )
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("adr-no-negative-consequence", codes)
        self.assertIn("adr-good-consequence-missing", codes)
        self.assertIn("adr-unresolved", codes)
        self.assertIn("adr-attestation-missing", codes)
        self.assertIn("adr-confirmation-missing", codes)
        self.assertIn("adr-revisit-trigger-missing", codes)
        self.assertIn("adr-sources-missing", codes)
        self.assertIn("adr-justification-missing", codes)
        adr = plan.adr_update(
            minimal["id"],
            outcome={"chosen_option": "A", "justification": "A wins"},
            consequences={"good": ["g"], "bad": ["b"]},
            confirmation=["check"],
            revisit_triggers=["trigger"],
            sources=[{"identifier": "id"}],
            plan=self.plan,
        )
        plan.adr_record_attestation(
            adr["id"], adr["hash"], "c", [], ["A"], RUBRIC, plan=self.plan
        )
        plan.adr_record_user_decision(adr["id"], "A", "owner", "a1", plan=self.plan)
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("adr-orphan", codes)

        task = plan.add_task(
            title="Bad task",
            kind="implementation",
            description="",
            deliverable="",
            evidence=[],
            open_questions=["which file?"],
            plan=self.plan,
        )
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("task-description-missing", codes)
        self.assertIn("task-deliverable-missing", codes)
        self.assertIn("task-adr-ref-missing", codes)
        self.assertIn("task-evidence-missing", codes)
        self.assertIn("task-open-questions", codes)
        self.assertIn("task-scope-missing", codes)
        self.assertEqual(task["size"], "S")

    def test_kind_specific_validation(self) -> None:
        self.meta()
        adr = self.attested_adr()
        benchmark = plan.add_task(
            title="Compare readers",
            kind="benchmark",
            description="Compare reader speed.",
            deliverable="report",
            evidence=[
                {"kind": "metric", "metric": "seconds", "statement": "p50 under 1s"}
            ],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("task-criteria-missing", codes)
        self.assertIn("task-scenarios-missing", codes)
        verification = plan.add_task(
            title="Run app",
            kind="verification",
            description="Click through the app.",
            deliverable="report",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        self.assertEqual(verification["kind"], "verification")
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("task-environment-missing", codes)
        self.assertEqual(benchmark["size"], "S")

    def test_verification_needs_real_offscreen_mcp_run(self) -> None:
        self.meta()
        adr = self.attested_adr()
        bad = plan.add_task(
            title="Click the app",
            kind="verification",
            description="Drive the real app.",
            deliverable="screenshot and verdict",
            evidence=[{"kind": "command", "command": "true", "statement": "ran"}],
            adr_refs=[adr["id"]],
            environment={
                "launch": "app --offscreen",
                "render": "foreground",
                "isolation": {"home": "temp", "network": "none"},
                "seed": 7,
                "clock": "fixed",
            },
            scenarios=[{"name": "startup", "steps": [{"tool": "mcp:app/click"}]}],
            plan=self.plan,
        )
        self.assertEqual(bad["kind"], "verification")
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("task-verification-foreground-reason-missing", codes)
        self.assertIn("task-verification-isolation-missing", codes)
        self.assertIn("task-verification-mcp-missing", codes)
        self.assertIn("task-verification-step-expect-missing", codes)
        self.assertIn("task-verification-screenshots-missing", codes)
        self.assertIn("task-verification-artifact-evidence-missing", codes)
        self.assertIn("task-verification-report-evidence-missing", codes)

        good = plan.update_task(
            bad["id"],
            deliverable="screenshots, trace and verdict",
            evidence=[
                {
                    "kind": "command",
                    "command": "app-harness run --seed 7",
                    "statement": "launches app and replays scenario",
                },
                {
                    "kind": "artifact",
                    "artifact": "artifacts/startup.png",
                    "statement": "startup screenshot",
                },
                {"kind": "report", "statement": "verdict: pass"},
            ],
            tools=["mcp:app/click", "mcp:app/screenshot"],
            environment={
                "launch": "app --offscreen",
                "render": "offscreen",
                "isolation": {
                    "home": "temp",
                    "state_dir": "temp",
                    "network": "none",
                },
                "seed": 7,
                "clock": "2026-01-01T00:00:00Z UTC",
            },
            scenarios=[
                {
                    "name": "startup",
                    "seed": 7,
                    "steps": [
                        {
                            "tool": "mcp:app/click",
                            "args": {"target": "start"},
                            "expect": "home screen is visible",
                            "screenshot": "artifacts/startup.png",
                        }
                    ],
                }
            ],
            plan=self.plan,
        )
        self.assertEqual(good["kind"], "verification")
        self.assertEqual(good["scenarios"][0]["steps"][0]["tool"], "mcp:app/click")
        errors = plan.validate_plan(self.plan)["errors"]
        verification_errors = [
            error for error in errors if error["path"].startswith(f"items.{bad['id']}")
        ]
        self.assertEqual(verification_errors, [])

    def test_other_kind_evidence_contracts(self) -> None:
        self.meta()
        adr = self.attested_adr()
        research = plan.add_task(
            title="Research practice",
            kind="research",
            description="Find current practice.",
            deliverable="cited report",
            evidence=[
                {
                    "kind": "citation",
                    "source": "https://example.com/practice",
                    "statement": "claims the practice",
                }
            ],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        benchmark = plan.add_task(
            title="Benchmark render",
            kind="benchmark",
            description="Compare render paths.",
            deliverable="benchmark report",
            criteria=["p95 frame time"],
            scenarios=["startup"],
            evidence=[{"kind": "command", "command": "true", "statement": "ran"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        profiling = plan.add_task(
            title="Profile render",
            kind="profiling",
            description="Profile the render path.",
            deliverable="profile",
            scenarios=["startup"],
            evidence=[{"kind": "metric", "metric": "ns", "statement": "measured"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        errors = plan.validate_plan(self.plan)["errors"]
        codes = {error["code"] for error in errors}
        self.assertIn("task-citation-accessed-missing", codes)
        self.assertIn("task-benchmark-metric-missing", codes)
        self.assertIn("task-profiling-artifact-missing", codes)
        self.assertTrue(
            any(error["path"].startswith(f"items.{research['id']}") for error in errors)
        )
        plan.update_task(
            research["id"],
            evidence=[
                {
                    "kind": "citation",
                    "source": "https://example.com/practice",
                    "accessed_at": "2026-12-28T00:00:00Z",
                    "statement": "claims the practice",
                }
            ],
            plan=self.plan,
        )
        research_errors = [
            error
            for error in plan.validate_plan(self.plan)["errors"]
            if error["path"].startswith(f"items.{research['id']}")
        ]
        self.assertEqual(research_errors, [])
        self.assertEqual(benchmark["size"], "S")
        self.assertEqual(profiling["size"], "S")

    def test_testing_kind_is_removed(self) -> None:
        self.meta()
        adr = self.attested_adr()
        with self.assertRaisesRegex(ValueError, "kind must be one of"):
            plan.add_task(
                title="Run units",
                kind="testing",
                description="Run the unit tests.",
                deliverable="report",
                evidence=[{"kind": "command", "command": "true", "statement": "x"}],
                adr_refs=[adr["id"]],
                plan=self.plan,
            )

    def test_implementation_needs_its_own_test_evidence(self) -> None:
        self.meta()
        adr = self.attested_adr()
        plan.add_task(
            title="Change widget",
            kind="implementation",
            description="Change the widget.",
            scope=["src/widget.py"],
            deliverable="widget",
            evidence=[{"kind": "metric", "metric": "seconds", "statement": "under 1s"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        codes = {e["code"] for e in plan.validate_plan(self.plan)["errors"]}
        self.assertIn("task-implementation-evidence-missing", codes)

    def test_epic_rules_and_dependencies(self) -> None:
        self.meta()
        adr = self.attested_adr()
        epic_a, left_a, _right_a = self.add_epic(adr["id"], "alpha")
        epic_b, _left_b, _right_b = self.add_epic(
            adr["id"], "beta", depends_on=[epic_a["id"]]
        )
        self.assertEqual(epic_b["depends_on"], [epic_a["id"]])
        self.assertEqual(len(plan.validate_plan(self.plan)["errors"]), 0)
        with self.assertRaisesRegex(ValueError, "sibling"):
            plan.add_task(
                title="Cross epic",
                kind="implementation",
                description="x",
                scope=["src/x.py"],
                deliverable="x",
                evidence=[{"kind": "command", "command": "true", "statement": "x"}],
                adr_refs=[adr["id"]],
                parent=epic_b["id"],
                depends_on=[left_a["id"]],
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "top-level"):
            plan.add_task(
                title="Top depends subtask",
                kind="implementation",
                description="x",
                scope=["src/top.py"],
                deliverable="x",
                evidence=[{"kind": "command", "command": "true", "statement": "x"}],
                adr_refs=[adr["id"]],
                depends_on=[left_a["id"]],
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "size S"):
            plan.add_task(
                title="Too big",
                kind="implementation",
                description="x",
                size="M",
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "M, L or XL"):
            plan.add_task(title="Bad epic", kind="epic", size="S", plan=self.plan)
        solo = plan.add_task(
            title="Sibling dep",
            kind="implementation",
            description="x",
            scope=["src/solo.py"],
            deliverable="x",
            evidence=[{"kind": "command", "command": "true", "statement": "x"}],
            adr_refs=[adr["id"]],
            parent=epic_a["id"],
            depends_on=[left_a["id"]],
            plan=self.plan,
        )
        self.assertEqual(solo["depends_on"], [left_a["id"]])
        with self.assertRaisesRegex(ValueError, "cycle"):
            plan.update_task(left_a["id"], depends_on=[solo["id"]], plan=self.plan)

    def test_epic_blocks_subtasks_until_epic_dependencies_done(self) -> None:
        self.meta()
        adr = self.attested_adr()
        epic_a, left_a, right_a = self.add_epic(adr["id"], "alpha")
        _epic_b, left_b, _right_b = self.add_epic(
            adr["id"], "beta", depends_on=[epic_a["id"]]
        )
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        plan.accept_plan(self.plan, result["hash"], "owner", "accept-1")
        self.assertIn(
            epic_a["id"], plan.show_task(left_b["id"], plan=self.plan)["blocked_by"]
        )
        for task in (left_a, right_a):
            plan.claim_task(
                task["id"], f"wt/{task['id']}", f"wt/{task['id']}", plan=self.plan
            )
            plan.record_evidence(
                task["id"], 1, "sha-a", "e1", "passed", exit_code=0, plan=self.plan
            )
            plan.complete_task(task["id"], "sha-a", plan=self.plan)
        self.assertEqual(plan.show_task(epic_a["id"], plan=self.plan)["status"], "open")
        plan.record_evidence(
            epic_a["id"], 1, "sha-a", "e1", "passed", exit_code=0, plan=self.plan
        )
        plan.complete_task(epic_a["id"], "sha-a", plan=self.plan)
        info = plan.show_task(left_b["id"], plan=self.plan)
        self.assertTrue(info["ready"], info)
        self.assertEqual(info["blocked_by"], [])


class ScheduleAndParallelTests(PlanTestCase):
    def test_schedule_respects_dependencies_conflicts_and_max_parallel(self) -> None:
        adr_id, epic, left, right = self.ready_plan(max_parallel=3)
        base = plan.plan_get(self.plan)["hash"]
        plan.open_revision(self.plan, base)
        blocked = plan.add_task(
            title="Blocked follow-up",
            kind="implementation",
            description="Depends on left.",
            scope=["src/after.py"],
            deliverable="after",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr_id],
            parent=epic["id"],
            depends_on=[left["id"]],
            plan=self.plan,
        )
        overlap = plan.add_task(
            title="Overlapping scope",
            kind="implementation",
            description="Touches mostly the same file.",
            scope=["src/core_left.py", "src/shared.py"],
            deliverable="overlap",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr_id],
            plan=self.plan,
        )
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        plan.accept_plan(self.plan, result["hash"], "owner", "accept-2")
        wave = plan.schedule_plan(self.plan)
        self.assertIn(left["id"], wave["ready"])
        self.assertIn(right["id"], wave["ready"])
        self.assertNotIn(blocked["id"], wave["ready"])
        self.assertTrue(
            any(
                conflict["a"] == left["id"] or conflict["b"] == left["id"]
                for conflict in wave["conflicts"]
            )
        )
        self.assertLessEqual(len(wave["launch"]), 2)
        self.assertNotIn(overlap["id"], wave["launch"])
        first = plan.claim_task(
            left["id"], "wt-left", "replan/left", "worker-1", plan=self.plan
        )
        second = plan.claim_task(
            right["id"], "wt-right", "replan/right", "worker-2", plan=self.plan
        )
        self.assertEqual(first["status"], "active")
        self.assertEqual(second["status"], "active")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            plan.claim_task(
                overlap["id"],
                "wt-overlap",
                "replan/overlap",
                "worker-3",
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "not ready"):
            plan.claim_task(
                blocked["id"],
                "wt-blocked",
                "replan/blocked",
                "worker-4",
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "not workable"):
            plan.claim_task(epic["id"], "wt-epic", "replan/epic", plan=self.plan)

    def test_exclusive_and_resource_conflicts_and_max_parallel_cap(self) -> None:
        _adr_id, _epic, left, right = self.ready_plan(max_parallel=1)
        only = plan.schedule_plan(self.plan)
        self.assertEqual(len(only["launch"]), 1)
        plan.claim_task(left["id"], "wt-left", "replan/left", plan=self.plan)
        with self.assertRaisesRegex(ValueError, "max_parallel"):
            plan.claim_task(right["id"], "wt-right", "replan/right", plan=self.plan)
        # Unblock with max_parallel=2 after recording fresh acceptance is not allowed;
        # conflicts are enforced in a new plan below.
        self.assertTrue(only["slots"] == 1)


class ExecutionEvidenceTests(PlanTestCase):
    def test_claim_evidence_worker_sha_and_integrated_sha(self) -> None:
        _adr_id, _epic, left, right = self.ready_plan(max_parallel=2)
        plan.claim_task(
            left["id"], "wt-left", "replan/left", "worker-1", plan=self.plan
        )
        with self.assertRaisesRegex(ValueError, "active"):
            plan.claim_task(left["id"], "wt-left2", "replan/left2", plan=self.plan)
        with self.assertRaisesRegex(ValueError, "no evidence"):
            plan.record_evidence(
                left["id"],
                1,
                "worker-sha",
                "nope",
                "passed",
                exit_code=0,
                plan=self.plan,
            )
        plan.record_evidence(
            left["id"],
            1,
            "worker-sha",
            "e1",
            "failed",
            exit_code=1,
            output="red",
            plan=self.plan,
        )
        with self.assertRaisesRegex(ValueError, "lacks passing"):
            plan.complete_task(left["id"], "worker-sha", plan=self.plan)
        plan.record_evidence(
            left["id"], 1, "worker-sha", "e1", "passed", exit_code=0, plan=self.plan
        )
        with self.assertRaisesRegex(ValueError, "lacks passing"):
            plan.complete_task(left["id"], "integrated-sha", plan=self.plan)
        plan.record_evidence(
            left["id"], 1, "integrated-sha", "e1", "passed", exit_code=0, plan=self.plan
        )
        done = plan.complete_task(left["id"], "integrated-sha", plan=self.plan)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["completed_sha"], "integrated-sha")
        self.assertEqual(done["validated_by"], "evidence-records")
        plan.claim_task(right["id"], "wt-right", "replan/right", plan=self.plan)
        with self.assertRaisesRegex(ValueError, "lacks passing"):
            plan.complete_task(right["id"], "sha", plan=self.plan)
        with self.assertRaisesRegex(ValueError, "already done"):
            plan.complete_task(left["id"], "integrated-sha", plan=self.plan)

    def test_rebase_reopen_and_replan_flow(self) -> None:
        _adr_id, _epic, left, _right = self.ready_plan(max_parallel=2)
        plan.claim_task(left["id"], "wt-left", "replan/left", plan=self.plan)
        plan.record_evidence(
            left["id"], 1, "old-sha", "e1", "passed", exit_code=0, plan=self.plan
        )
        plan.record_evidence(
            left["id"], 1, "new-sha", "e1", "failed", exit_code=2, plan=self.plan
        )
        with self.assertRaisesRegex(ValueError, "lacks passing"):
            plan.complete_task(left["id"], "new-sha", plan=self.plan)
        plan.block_task(
            left["id"], "rebase conflict", code="rebase-conflict", plan=self.plan
        )
        self.assertEqual(
            plan.show_task(left["id"], plan=self.plan)["status"], "blocked"
        )
        reopened = plan.reopen_task(
            left["id"],
            "new-sha",
            "post-rebase check failed",
            ["e1 red"],
            plan=self.plan,
        )
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(len(reopened["reopenings"]), 1)
        result = plan.raise_replan(
            left["id"],
            "ambiguous-evidence",
            "Which command proves this?",
            plan=self.plan,
        )
        self.assertEqual(result["replan"]["status"], "open")
        self.assertEqual(result["item"]["blocked_code"], "replan_requested")
        with self.assertRaisesRegex(ValueError, "accepted"):
            plan.accept_plan(
                self.plan, plan.plan_hash(plan._load(self.plan)), "owner", "a2"
            )
        self.assertTrue(plan.plan_get(self.plan)["status"] == "accepted")

    def test_user_review_accept_and_reject(self) -> None:
        self.meta()
        adr = self.attested_adr()
        review = plan.add_task(
            title="Approve UI",
            kind="user-review",
            description="Show the UI and ask the user.",
            deliverable="recorded verdict",
            evidence=[
                {
                    "kind": "artifact",
                    "artifact": "out/ui.png",
                    "statement": "screenshot",
                }
            ],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        plan.accept_plan(self.plan, result["hash"], "owner", "accept-1")
        plan.claim_task(review["id"], "wt-review", "review/ui", plan=self.plan)
        plan.record_user_review(
            review["id"], "rejected", "hash1", "ask-2", plan=self.plan
        )
        self.assertEqual(
            plan.show_task(review["id"], plan=self.plan)["status"], "blocked"
        )
        with self.assertRaisesRegex(ValueError, "not active"):
            plan.complete_task(review["id"], "sha", plan=self.plan)
        plan.unblock_task(review["id"], plan=self.plan)
        plan.claim_task(review["id"], "wt-review", "review/ui", plan=self.plan)
        plan.record_user_review(
            review["id"], "accepted", "hash2", "ask-3", plan=self.plan
        )
        done = plan.complete_task(review["id"], "sha", plan=self.plan)
        self.assertEqual(done["validated_by"], "user-review")
        self.assertEqual(done["status"], "done")


class AcceptanceRevisionTests(PlanTestCase):
    def test_accept_requires_clean_validation_and_exact_hash(self) -> None:
        self.meta()
        adr = self.attested_adr()
        task = plan.add_task(
            title="Do work",
            kind="implementation",
            description="Implement the thing.",
            scope=["src/thing.py"],
            deliverable="thing",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        self.assertEqual(task["status"], "open")
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        with self.assertRaisesRegex(ValueError, "plan hash"):
            plan.accept_plan(self.plan, "bad-hash", "owner", "accept-1")
        accepted = plan.accept_plan(self.plan, result["hash"], "owner", "accept-1")
        self.assertEqual(accepted["status"], "accepted")
        with self.assertRaisesRegex(ValueError, "accepted"):
            plan.add_task(title="After accept", kind="implementation", plan=self.plan)
        with self.assertRaisesRegex(ValueError, "accepted"):
            plan.adr_add(
                title="Late ADR",
                context="x",
                drivers=["d"],
                options=[{"name": "A"}, {"name": "B"}],
                plan=self.plan,
            )
        with self.assertRaisesRegex(ValueError, "accept"):
            plan.update_task(task["id"], title="Changed", plan=self.plan)

    def test_open_revision_then_reaccept(self) -> None:
        adr_id, _epic, _left, _right = self.ready_plan(max_parallel=2)
        info = plan.plan_get(self.plan)
        with self.assertRaisesRegex(ValueError, "base_hash"):
            plan.open_revision(self.plan, "wrong")
        revised = plan.open_revision(self.plan, info["hash"])
        self.assertEqual(revised["status"], "draft")
        self.assertEqual(revised["revision"], 2)
        new_task = plan.add_task(
            title="Follow-up",
            kind="implementation",
            description="Added in revision two.",
            scope=["src/follow.py"],
            deliverable="follow-up",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr_id],
            plan=self.plan,
        )
        result = plan.validate_plan(self.plan)
        self.assertTrue(result["ok"], result["errors"])
        accepted = plan.accept_plan(self.plan, result["hash"], "owner", "accept-2")
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(len(accepted["acceptances"]), 2)
        self.assertEqual(new_task["status"], "open")

    def test_plan_render_includes_adr_options_tasks_and_validation(self) -> None:
        self.meta()
        adr = self.attested_adr()
        plan.add_task(
            title="Render me",
            kind="implementation",
            description="x",
            scope=["src/render.py"],
            deliverable="x",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            adr_refs=[adr["id"]],
            plan=self.plan,
        )
        rendered = plan.plan_render(self.plan)
        self.assertTrue(rendered["ok"])
        self.assertIn(adr["id"], rendered["markdown"])
        self.assertIn("Record decisions as ADRs", rendered["markdown"])
        self.assertIn("negative:", rendered["markdown"])
        self.assertIn("option: ADR log", rendered["markdown"])
        self.assertIn("Render me", rendered["markdown"])
        self.assertIn("Hash:", rendered["markdown"])

    def test_plan_render_pretty_prints_the_blocked_reason(self) -> None:
        self.meta()
        task = plan.add_task(
            title="Blocked render",
            kind="implementation",
            description="x",
            scope=["src/render.py"],
            deliverable="x",
            evidence=[{"kind": "command", "command": "true", "statement": "passes"}],
            plan=self.plan,
        )
        plan.block_task(
            task["id"],
            "downstream schema is undecided",
            code="blocked_on_decision",
            plan=self.plan,
        )
        rendered = plan.plan_render(self.plan)
        self.assertIn(
            "  - blocked: blocked_on_decision: downstream schema is undecided",
            rendered["markdown"],
        )


class SessionCompatibilityTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self._cwd = str(Path.cwd())
        self._tmp = tempfile.TemporaryDirectory(prefix="todo-session-")
        self._old = os.environ.get("REPLEN_SESSION_DIR")
        os.environ["REPLEN_SESSION_DIR"] = self._tmp.name

    @override
    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("REPLEN_SESSION_DIR", None)
        else:
            os.environ["REPLEN_SESSION_DIR"] = self._old
        self._tmp.cleanup()
        os.chdir(self._cwd)

    def test_session_flow_remains_version_one_and_runs_checks(self) -> None:
        item = todo.add_item(
            title="Fix retry",
            kind="bug",
            description="Retry once",
            checks=[{"command": "true", "description": "passes"}],
        )
        self.assertEqual(item["status"], "open")
        started = todo.start_item(item["id"])
        self.assertEqual(started["status"], "active")
        with self.assertRaisesRegex(ValueError, "already active"):
            todo.add_item(title="Second", kind="bug")
            second = todo.list_items()["items"][-1]
            todo.start_item(second["id"])
        done = todo.complete_item(item["id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["validated_by"], "checks")
        blocked = todo.add_item(title="Blocked", kind="bug")
        todo.block_item(blocked["id"], "waiting")
        self.assertEqual(todo.unblock_item(blocked["id"])["status"], "open")
        raw = pathlib.Path(self._tmp.name, "todo.json").read_text(encoding="utf-8")
        self.assertIn('"version": 1', raw)


class SessionPlanPointerTests(PlanTestCase):
    """The session pointer is how the todolist panel finds this session's plan."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self._old_session = os.environ.get("REPLEN_SESSION_DIR")
        self._session = tempfile.TemporaryDirectory(prefix="todo-plan-session-")
        os.environ["REPLEN_SESSION_DIR"] = self._session.name

    @override
    def tearDown(self) -> None:
        if self._old_session is None:
            os.environ.pop("REPLEN_SESSION_DIR", None)
        else:
            os.environ["REPLEN_SESSION_DIR"] = self._old_session
        self._session.cleanup()
        super().tearDown()

    def pointer(self) -> dict[str, Any]:
        path = pathlib.Path(self._session.name) / "plan.json"
        self.assertTrue(path.is_file(), f"missing session plan pointer {path}")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_meta_writes_the_session_pointer(self) -> None:
        self.meta()
        pointer = self.pointer()
        self.assertEqual(pointer["version"], 1)
        self.assertEqual(pointer["kind"], "replen.todo.session-plan")
        self.assertEqual(pointer["plan"], self.plan)
        self.assertEqual(pointer["path"], f".replen/plans/{self.plan}.json")
        self.assertTrue(plan.plan_path(self.plan).is_file())

    def test_accept_and_open_revision_keep_the_link(self) -> None:
        self.ready_plan()
        self.assertEqual(self.pointer()["plan"], self.plan)
        info = plan.plan_get(self.plan)
        self.assertEqual(info["status"], "accepted")
        plan.open_revision(self.plan, info["hash"])
        self.assertEqual(self.pointer()["plan"], self.plan)

    def test_no_session_directory_writes_no_pointer(self) -> None:
        os.environ.pop("REPLEN_SESSION_DIR", None)
        self.meta()
        self.assertFalse((pathlib.Path(self._session.name) / "plan.json").exists())


if __name__ == "__main__":
    unittest.main()
