import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker"))

from autotranslate.manual_review.ai_approval import AISettings
from autotranslate.manual_review.evaluator import InvalidAssessment, POLICY_VERSION, ReviewEvaluator
from autotranslate.manual_review.qualification import qualify
from autotranslate.manual_review.worker import AIReviewWorker, choose_action
from autotranslate.persistence.state_store import StateStore


def cue(number):
    return {"cueNumber": number, "sourceText": "John Smith said we should leave now.",
            "targetText": "John Smith said we should leave now.", "rules": ["copied_source"]}


def verdict(number, outcome):
    return {"cueNumber": number, "verdict": outcome, "category": "none" if outcome == "accept" else "copied",
            "reason": "The surrounding dialogue is untranslated.", "confidence": .95}


def reply(*items):
    return Mock(json=Mock(return_value={"message": {"content": json.dumps({"cues": list(items)})}}))


class EvaluatorTests(unittest.TestCase):
    def test_quality_gate_requires_each_language_to_qualify_independently(self):
        files = [{"fileId": i, "targetLanguage": "et", "seriesId": "held-out",
                  "split": "held_out", "originalAcceptable": i >= 20, "publishedAcceptable": True,
                  "outcome": "accepted", "sentToWholeFileRetry": i < 20, "seconds": 1}
                 for i in range(50)]
        data = {"model": "model", "policy": POLICY_VERSION, "files": files}
        report = qualify(data)["languages"]
        self.assertTrue(report["et"]["qualified"])
        self.assertFalse(report["sv"]["qualified"])
        files[0]["publishedAcceptable"] = False
        self.assertFalse(qualify(data)["languages"]["et"]["qualified"])
        files.append({**files[0], "fileId": "tuning", "split": "tuning"})
        with self.assertRaises(ValueError):
            qualify(data)

    def test_partial_and_duplicate_results_are_rejected(self):
        for result in (reply(verdict(1, "accept")), reply(verdict(1, "accept"), verdict(1, "accept"))):
            evaluator = ReviewEvaluator(AISettings("http://mock", "model", format_retries=0),
                                        Mock(return_value=result))
            with self.assertRaises(InvalidAssessment):
                evaluator.assess([cue(1), cue(2)], "en", "et")

    def test_uncertain_second_pass_and_no_cache_shortcut(self):
        transport = Mock(side_effect=[reply(verdict(1, "uncertain")), reply(verdict(1, "retry_cue"))])
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), transport)
        result = evaluator.assess([cue(1)], "en", "et")
        self.assertEqual(result[1]["verdict"], "retry_cue")
        self.assertEqual(transport.call_count, 2)
        self.assertIn("John Smith said we should leave now.", transport.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertIn("format", transport.call_args.kwargs["json"])

    def test_policy_boundaries(self):
        cues = [cue(number) for number in range(1, 7)]
        self.assertEqual(choose_action(cues[:1], {1: verdict(1, "uncertain")}, 10)[0], "repair")
        self.assertEqual(choose_action(cues[:1], {1: verdict(1, "accept")}, 10)[0], "publish")
        self.assertEqual(choose_action(cues, {i: verdict(i, "retry_cue") for i in range(1, 7)}, 100)[0], "regenerate")
        self.assertEqual(choose_action(cues, {i: verdict(i, "uncertain") for i in range(1, 7)}, 100)[0], "manual")


class DurableReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "state.sqlite3"
        self.store = StateStore(self.db)
        self.addCleanup(lambda: self.store.close())
        self.source = self.root / "source.en.srt"
        self.candidate = self.root / "retained.et.srt"
        self.target = self.root / "source.et.srt"
        self.source.write_bytes(b"source")
        self.candidate.write_bytes(b"retained")
        self.source_hash = hashlib.sha256(b"source").hexdigest()
        self.digest = hashlib.sha256(b"retained").hexdigest()
        self.plan, _ = self.store.schedule_retry_plan(
            item_type="episodes", item_id=1, source_language="en", target_language="et",
            source_path=self.source, source_hash=self.source_hash, target_path=self.target,
            series_key="sonarr:1", failure_class="whole_file", rules=["copied_source"],
            state="regeneration_waiting", artifact_path=self.candidate, failed_output_hash=self.digest,
            eligible_completed_cycle=0,
        )
        self.store.hold_retry_for_review(self.plan["id"], "unresolved_cues")

    def claim(self):
        self.assertTrue(self.store.enqueue_ai_review(self.plan["id"], "model", POLICY_VERSION, "auto"))
        return self.store.claim_ai_review("model", POLICY_VERSION, automatic=True)

    def test_regeneration_retires_publication_and_replay_cannot_submit_twice(self):
        self.store.record_publication(target=self.target, candidate=self.candidate, candidate_hash=self.digest,
                                      source_path=self.source, source_hash=self.source_hash,
                                      expected_target_hash=None, payload={})
        job = self.claim()
        self.assertIn(self.candidate, self.store.protected_artifact_paths())
        self.assertEqual(self.store.finish_ai_review(job, "regenerate", {}), "regenerate")
        self.assertIsNone(self.store.publication_for_target(self.target))
        self.assertEqual(self.store.finish_ai_review(job, "regenerate", {}), "superseded")
        self.assertEqual(self.store.ai_review_diagnostics()["retranslations"], 1)
        due = self.store.claim_due_retry_plans(0, limit=1)
        self.assertEqual([row["id"] for row in due], [self.plan["id"]])
        self.assertEqual(self.store.claim_due_retry_plans(0, limit=1), [])

    def test_restart_preserves_destination_and_repair_budget(self):
        job = self.claim()
        self.assertIsNone(self.store.snapshot_ai_destination(job, None))
        self.assertTrue(self.store.begin_ai_cue_repair(job))
        self.store.close()
        self.store = StateStore(self.db)
        self.store.recover_ai_review_jobs("model", POLICY_VERSION, "auto", {"et"})
        recovered = self.store.claim_ai_review("model", POLICY_VERSION, automatic=True)
        self.assertEqual(recovered["id"], job["id"])
        self.assertIsNone(self.store.snapshot_ai_destination(recovered, "new-target"))
        self.assertFalse(self.store.begin_ai_cue_repair(recovered))

    def test_shadow_holds_unsubmitted_retranslation(self):
        job = self.claim()
        self.assertEqual(self.store.finish_ai_review(job, "regenerate", {}), "regenerate")
        self.store.recover_ai_review_jobs("model", POLICY_VERSION, "shadow", {"et"})
        self.store.reactivate_changed_manual_reviews("test")
        self.assertEqual(self.store.claim_due_retry_plans(0, limit=1), [])
        self.assertEqual(self.store.retry_plan(self.plan["id"])["lastDeferralClass"], "manual_review")

    def test_isolated_repair_is_reassessed_before_publish(self):
        job = self.claim()
        original = cue(1)
        repaired = {**original, "targetText": "John Smith ütles, et peaksime nüüd lahkuma."}
        evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                    assess=Mock(side_effect=[{1: verdict(1, "uncertain")},
                                                             {1: verdict(1, "accept")}]))
        stage = self.root / "stage.srt"
        adapter = SimpleNamespace(
            inspect=Mock(return_value={"plan": self.plan, "cues": [original], "dialogue": 10, "structural": False}),
            can_repair=Mock(return_value=True), repair=Mock(return_value=(stage, {1}, [repaired])),
            commit=Mock(return_value="publish"), cleanup_stage=Mock())
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        self.assertEqual(worker.process(job), "publish")
        self.assertEqual(evaluator.assess.call_args.args[0], [repaired])
        self.assertEqual(adapter.commit.call_args.args[2], "publish")
        self.assertEqual(adapter.commit.call_args.args[3]["unresolvedCueIds"], [])

    def test_large_ambiguous_candidate_escalates(self):
        job = self.claim()
        evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                    assess=Mock(return_value={1: verdict(1, "uncertain")}))
        adapter = SimpleNamespace(
            inspect=Mock(return_value={"plan": self.plan, "cues": [cue(1)], "dialogue": 9, "structural": False}),
            commit=Mock(return_value="manual"))
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        self.assertEqual(worker.process(job), "manual")
        self.assertEqual(adapter.commit.call_args.args[3]["unresolvedCueIds"], [1])

    def test_outage_waits_and_human_action_supersedes(self):
        job = self.claim()
        evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                    assess=Mock(side_effect=requests.ConnectionError()))
        adapter = SimpleNamespace(inspect=Mock(return_value={"plan": self.plan, "cues": [cue(1)]}), changed=Mock())
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        worker.process(job)
        state = self.store.latest_ai_review(self.plan["id"])
        self.assertEqual((state["state"], state["attempts"]), ("queued", 1))
        self.assertIsNone(self.store.claim_ai_review("model", POLICY_VERSION, automatic=True))
        held = self.store.retry_plan(self.plan["id"])
        self.store.dismiss_manual_review(held["id"], held["updatedAt"])
        self.assertFalse(self.store.ai_review_job_is_current(job))

    def test_candidate_flows_from_worker_to_publication_journal(self):
        from threading import RLock
        from autotranslate.manual_review import ManualReviewService, RecheckResult
        from autotranslate.manual_review.recovery import ReviewRecovery
        from autotranslate.scheduling.locks import ArtifactAccessCoordinator
        from autotranslate.subtitles.publication import publish_journaled

        srt = b"1\n00:00:01,000 --> 00:00:02,000\nJohn Smith\n"
        self.source.write_bytes(srt)
        self.candidate.write_bytes(srt)
        digest = hashlib.sha256(srt).hexdigest()
        plan, _ = self.store.schedule_retry_plan(
            item_type="episodes", item_id=2, source_language="en", target_language="et",
            source_path=self.source, source_hash=digest, target_path=self.target,
            series_key="sonarr:2", failure_class="whole_file", rules=["copied_source"],
            state="regeneration_waiting", artifact_path=self.candidate, failed_output_hash=digest,
            eligible_completed_cycle=0,
        )
        self.store.hold_retry_for_review(plan["id"], "unresolved_cues")
        issue = SimpleNamespace(rule="copied_source", cue_index=0, cue_number=1)

        def validate(_plan, source, candidate, media, *, ai_approvals=()):
            return RecheckResult(bool(ai_approvals), "test", "test",
                                 SimpleNamespace(issues=[] if ai_approvals else [issue]))

        service = ManualReviewService(self.store, managed_roots=[self.root], quarantine_root=self.root, validate=validate)
        adapter = ReviewRecovery(service, validate)
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), Mock(return_value=reply(verdict(1, "accept"))))
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        lock = RLock()
        services = SimpleNamespace(_artifact_access=ArtifactAccessCoordinator(), _find_sidecar_video=lambda _: None,
                                   _target_repair_lock=lambda _: lock, _VALIDATION_CONFIG_FINGERPRINT="test")
        self.assertTrue(worker.enqueue(plan["id"]))
        job = self.store.claim_ai_review("model", POLICY_VERSION, automatic=True)
        with patch("autotranslate.manual_review.recovery.runtime", services):
            self.assertEqual(worker.process(job), "publish")
        row = self.store.publication_for_target(self.target)
        self.assertEqual(row["payload"]["aiApprovals"][0]["findings"], ["copied_source"])
        self.assertEqual(self.store.cue_decision_snapshot(plan)["decisions"], [])
        self.target.write_bytes(b"concurrent external subtitle")
        self.assertFalse(publish_journaled(row, self.store, completed_cycle=0, lock=lock))
        self.assertEqual(self.target.read_bytes(), b"concurrent external subtitle")

    def test_v20_upgrade_preserves_advisory_evidence(self):
        previous = sqlite3.connect(self.db)
        with previous:
            previous.execute("DROP TABLE ai_review_retranslations")
            previous.execute("DROP TABLE ai_review_jobs")
            previous.execute("DROP TABLE ai_review_backlog_cycle")
            previous.execute("PRAGMA user_version=20")
            previous.execute("""INSERT INTO manual_review_ai_suggestions VALUES(?,?,?,?,?,?,?,?,?)""",
                             (self.plan["id"], 1, self.source_hash, self.digest, "approve", .9, "reason", "old", 0))
        previous.close()
        self.store.close()
        self.store = StateStore(self.db)
        self.assertEqual(self.store._fetchone("PRAGMA user_version")[0], 21)
        self.assertEqual(self.store.ai_triage_snapshot(self.plan["id"], self.source_hash, self.digest)[1]["model"], "old")
        self.assertIsNotNone(self.claim())
