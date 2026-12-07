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
from autotranslate.manual_review.worker import AIReviewWorker, ELIGIBILITY, choose_action
from autotranslate.persistence.state_store import StateStore


def cue(number):
    return {"cueNumber": number, "sourceText": "John Smith said we should leave now.",
            "targetText": "John Smith said we should leave now.", "rules": ["copied_source"]}


def verdict(number, outcome):
    return {"cueNumber": number, "verdict": outcome, "category": "none" if outcome == "accept" else "copied",
            "reason": "The dialogue in this cue is untranslated.", "confidence": .95,
            "evidence": "said we should leave now" if outcome == "retry_cue" else ""}


def reply(*items):
    return Mock(status_code=200, json=Mock(return_value={"message": {"content": json.dumps({"cues": list(items)})}}))


def inventory(*names):
    return Mock(status_code=200, json=Mock(return_value={"models": [{"name": name} for name in names]}))


def loaded():
    return Mock(return_value=inventory("model:latest"))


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
            post = Mock(return_value=result)
            evaluator = ReviewEvaluator(AISettings("http://mock", "model", format_retries=0),
                                        post, get=loaded())
            verdicts = evaluator.assess([cue(1), cue(2)], "en", "et")
            self.assertEqual(post.call_count, 2)
            self.assertTrue(all(value["incomplete"] for value in verdicts.values()))

    def test_context_windows_by_position_and_only_uncertain_cues_expand(self):
        from autotranslate.manual_review.recovery import ReviewRecovery
        from autotranslate.subtitles.foundation import SubtitleCue

        originals = [SubtitleCue(n * 10, "", ["English"]) for n in range(1, 13)]
        targets = [SubtitleCue(n * 10, "", ["Swedish"]) for n in range(1, 13)]
        cues = ReviewRecovery._evidence(originals, targets, [], {10, 60, 120})
        post = Mock(side_effect=[
            reply(verdict(10, "accept"), verdict(60, "uncertain"), verdict(120, "accept")),
            reply(verdict(60, "accept")),
        ])
        ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded()).assess(cues, "en", "sv")
        first, second = [json.loads(c.kwargs["json"]["messages"][1]["content"])["cues"]
                         for c in post.call_args_list]
        self.assertEqual([[n["offset"] for n in c["context"]] for c in first],
                         [[1, 2, 3], [-3, -2, -1, 1, 2, 3], [-3, -2, -1]])
        self.assertEqual([c["cueNumber"] for c in second], [60])
        self.assertEqual([n["offset"] for n in second[0]["context"]], [-5,-4,-3,-2,-1,1,2,3,4,5])
        self.assertEqual(second[0]["context"][0]["targetText"], "Swedish")

    def test_review_rubric_examples_and_conservative_outcomes(self):
        examples = [
            ('♪ "Do I Wanna Know?" by Arctic Monkeys ♪', '♪ "Do I Wanna Know?" av Arctic Monkeys ♪', "accept"),
            ('♪ "Starburster" by Fontaines D.C. ♪', '♪ "Starburster" av Fontaines D.C. ♪', "accept"),
            ('♪ "Starburster" by Fontaines D.C. ♪', '♪ "Starburster" av Fontaines D.C. ♪', "accept"),
            ("Nan. Richie Stevenson?", "Nan. Richie Stevenson?", "uncertain"),
            (cue(1)["sourceText"], cue(1)["targetText"], "retry_cue"),
        ]
        cues = [{**cue(n), "sourceText": source, "targetText": target} for n, (source, target, _) in enumerate(examples, 1)]
        cues[3]["context"] = [{"cueNumber": 5, "offset": 1, "sourceText": "Me and Richie go way back.",
                               "targetText": "Jag och Richie har känt varandra länge."}]
        post = Mock(side_effect=[reply(verdict(4, "uncertain"), verdict(5, "retry_cue")),
                                 reply(verdict(4, "uncertain"))])
        results = ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded()).assess(cues, "en", "sv")
        prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("Song titles, artist names, and confirmed character names", prompt)
        self.assertIn("does not excuse untranslated dialogue", prompt)
        self.assertEqual([results[n]["provenance"] for n in (1, 2, 3)], ["music_credit"] * 3)
        self.assertEqual(choose_action(cues, results, 100), ("manual", {4, 5}))

    def test_only_complete_matching_credits_bypass_ollama(self):
        source = '♪ "Do I Wanna Know?"\nby Arctic Monkeys ♪'
        target = '♪ “Do I Wanna Know?” av Arctic Monkeys ♪'
        valid = {**cue(1), "sourceText": source, "targetText": target}
        get, post = Mock(), Mock()
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), post, get=get)
        self.assertEqual(evaluator.assess([valid], "en", "sv")[1]["provenance"], "music_credit")
        get.assert_not_called()
        post.assert_not_called()
        for variant in (
            {**valid, "targetText": target.replace("Arctic Monkeys", "Another Artist")},
            {**valid, "targetText": target.replace("Wanna Know", "Want to Know")},
            {**valid, "targetText": target + " Leave now."},
            {**valid, "sourceText": "♪ I want to go home ♪", "targetText": "♪ I want to go home ♪"},
            {**valid, "rules": ["copied_source", "unexpected_script"]},
        ):
            post = Mock(return_value=reply(verdict(1, "accept")))
            result = ReviewEvaluator(evaluator.settings, post, get=loaded()).assess([variant], "en", "sv")
            post.assert_called_once()
            self.assertNotIn("provenance", result[1])

    def test_unsupported_retry_gets_one_wider_pass_and_cannot_trigger_repair(self):
        current = {**cue(1), "context": [
            {"cueNumber": i + 10, "offset": i, "sourceText": "Neighbor", "targetText": "Neighbor"}
            for i in (-5, -4, -3, -2, -1, 1, 2, 3, 4, 5)
        ]}
        for unsupported in (
            {**verdict(1, "retry_cue"), "category": "none"},
            {**verdict(1, "retry_cue"), "evidence": "Neighbor"},
            {**verdict(1, "retry_cue"), "evidence": ""},
        ):
            post = Mock(return_value=reply(unsupported))
            results = ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded()).assess([current], "en", "sv")
            first, second = [json.loads(c.kwargs["json"]["messages"][1]["content"])["cues"][0]
                             for c in post.call_args_list]
            self.assertEqual((len(first["context"]), len(second["context"])), (6, 10))
            self.assertIn("priorIssue", second)
            self.assertFalse(results[1].get("incomplete", False))
            self.assertEqual(choose_action([current], results, 100), ("manual", {1}))

    def test_supported_retry_uses_the_correct_side_of_the_cue(self):
        current = {**cue(1), "sourceText": "We should leave now", "targetText": "Vi borde stanna"}
        for category, evidence in (("omission", "leave now"), ("mistranslation", "borde stanna")):
            post = Mock(return_value=reply({**verdict(1, "retry_cue"), "category": category, "evidence": evidence}))
            results = ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded()).assess([current], "en", "sv")
            post.assert_called_once()
            self.assertEqual(choose_action([current], results, 100), ("repair", {1}))

    def test_uncertain_second_pass_and_no_cache_shortcut(self):
        transport = Mock(side_effect=[reply(verdict(1, "uncertain")), reply(verdict(1, "retry_cue"))])
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), transport, get=loaded())
        result = evaluator.assess([cue(1)], "en", "et")
        self.assertEqual(result[1]["verdict"], "retry_cue")
        self.assertEqual(transport.call_count, 2)
        self.assertIn("John Smith said we should leave now.", transport.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertIn("format", transport.call_args.kwargs["json"])

    def test_exact_model_warmed_once_and_checked_again(self):
        get = Mock(side_effect=[inventory("model:other"), inventory("model:latest")])
        post = Mock(side_effect=[reply(), reply(verdict(1, "accept"))])
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), post, get=get)
        report = Mock()
        evaluator.assess([cue(1)], "en", "et", report=report)
        self.assertEqual(get.call_count, 2)
        warm, inference = [call.kwargs for call in post.call_args_list]
        self.assertEqual(warm["json"]["messages"], [])
        self.assertEqual(warm["timeout"], (5, 300))
        self.assertEqual(inference["timeout"], (5, 180))
        self.assertEqual(inference["json"]["options"]["num_predict"], 2048)
        self.assertNotIn(cue(1)["sourceText"], str(report.call_args_list))

    def test_warmup_failure_sends_no_inference(self):
        post = Mock(side_effect=requests.ReadTimeout())
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), post,
                                    get=Mock(return_value=inventory()))
        with self.assertRaises(requests.ReadTimeout):
            evaluator.assess([cue(1)], "en", "et")
        self.assertEqual(post.call_count, 1)

    def test_thinking_limit_falls_back_once_and_prevents_recovery(self):
        limited = Mock(status_code=200, json=Mock(return_value={"done_reason": "length"}))
        post = Mock(side_effect=[reply(verdict(1, "uncertain")), limited, reply()])
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded())
        results = evaluator.assess([cue(1)], "en", "et")
        bodies = [call.kwargs["json"] for call in post.call_args_list]
        self.assertEqual([body["think"] for body in bodies], [False, True, False])
        self.assertEqual([body["options"]["num_predict"] for body in bodies], [2048, 3072, 512])
        self.assertEqual(choose_action([cue(1)], results, 100), ("manual", {1}))

    def test_first_pass_limit_splits_one_time(self):
        limited = Mock(status_code=200, json=Mock(return_value={"done_reason": "length"}))
        post = Mock(side_effect=[limited, reply(verdict(1, "accept")), limited])
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"), post, get=loaded())
        results = evaluator.assess([cue(1), cue(2)], "en", "et")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(results[1]["verdict"], "accept")
        self.assertTrue(results[2]["incomplete"])

    def test_policy_boundaries(self):
        cues = [cue(number) for number in range(1, 7)]
        self.assertEqual(choose_action(cues[:1], {1: verdict(1, "uncertain")}, 10)[0], "manual")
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

    def test_exact_hash_v3_approval_survives_v4_only_after_publication(self):
        approval = {"cueNumber": 1, "findings": ["copied_source"]}
        publication = self.store.record_publication(
            target=self.target, candidate=self.candidate, candidate_hash=self.digest,
            source_path=self.source, source_hash=self.source_hash, expected_target_hash=None,
            payload={"operation": "ai_review", "aiModel": "model", "aiPolicy": "subtitle-review-v3",
                     "validationFingerprint": "test", "aiApprovals": [approval]},
        )
        def findings(candidate_hash):
            return self.store.ai_review_validation_findings(
                self.target, self.source_hash, candidate_hash, "model", POLICY_VERSION, "test")
        self.assertEqual(findings(self.digest), ())
        self.store.finish_publication(publication, "published")
        self.assertEqual(findings(self.digest), (approval,))
        self.assertEqual(findings("different"), ())

    def test_legacy_backlog_checks_readability_and_stays_shadow(self):
        self.store.hold_retry_for_review(self.plan["id"], "end-of-cycle repair finished with quarantined")
        readable = Mock(return_value=False)
        self.store.admit_ai_review_backlog(1, "model", POLICY_VERSION, "shadow", (), ELIGIBILITY, readable)
        self.assertIsNone(self.store.latest_ai_review(self.plan["id"]))
        readable.return_value = True
        self.store.admit_ai_review_backlog(2, "model", POLICY_VERSION, "shadow", (), ELIGIBILITY, readable)
        job = self.store.claim_ai_review("model", POLICY_VERSION, automatic=True)
        self.assertEqual((job["intent"], job["backlog"]), ("shadow", 1))
        evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                    assess=Mock(return_value={1: verdict(1, "accept")}))
        adapter = SimpleNamespace(emit=Mock(), commit=Mock(return_value="shadow"),
                                  inspect=Mock(return_value={"plan": self.plan, "cues": [cue(1)],
                                                             "dialogue": 10, "structural": False}))
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="shadow", languages={}, retry_limit=0)
        self.assertEqual(worker.process(job), "shadow")
        self.assertEqual(adapter.commit.call_args.args[2], "shadow")
        self.assertEqual(adapter.commit.call_args.args[3]["proposedAction"], "publish")
        self.assertIsNone(self.store.publication_for_target(self.target))

    def test_stable_marker_admits_custom_message_on_current_revision(self):
        plan_id = self.plan["id"]
        self.store.hold_retry_for_review(plan_id, "New operator-facing text")
        plan = self.store.retry_plan(plan_id)
        self.store.mark_ai_review_eligible(plan_id, plan["updatedAt"], "retained_validation_candidate")
        args = (plan_id, "model", POLICY_VERSION, "shadow")
        self.assertTrue(self.store.enqueue_ai_review(*args, eligibility=ELIGIBILITY))
        self.store.hold_retry_for_review(plan_id, "Publication failed")
        self.assertFalse(self.store.enqueue_ai_review(*args, eligibility=ELIGIBILITY))

    def test_pending_v1_advisory_survives_policy_upgrade(self):
        self.store.enqueue_ai_review(self.plan["id"], "model", "subtitle-review-v1", "advisory")
        original = self.store.latest_ai_review(self.plan["id"])
        self.store.close()
        with sqlite3.connect(self.db) as previous:
            previous.execute("DROP TABLE ai_review_eligibility")
            previous.execute("PRAGMA user_version=21")
        previous.close()
        self.store = StateStore(self.db)
        self.assertEqual(self.store._fetchone("PRAGMA user_version")[0], 22)
        self.store.recover_ai_review_jobs("model", POLICY_VERSION, "shadow", ())
        updated = self.store.claim_ai_review("model", POLICY_VERSION, automatic=True)
        self.assertEqual((updated["id"], updated["policy"]), (original["id"], POLICY_VERSION))

    def test_request_failures_are_distinguished_in_status_and_logs(self):
        for error, code, state in (
            (requests.ReadTimeout(), "ollama_read_timeout", "queued"),
            (requests.HTTPError(response=Mock(status_code=503)), "ollama_http_error", "queued"),
            (requests.HTTPError(response=Mock(status_code=404)), "ollama_configuration", "done"),
            (InvalidAssessment("Ollama returned incomplete or invalid cue verdicts"),
             "ollama_invalid_output", "done"),
        ):
            with self.subTest(code=code):
                job = self.claim()
                evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                            assess=Mock(side_effect=error))
                adapter = SimpleNamespace(emit=Mock(), changed=Mock(),
                                          inspect=Mock(return_value={"plan": self.plan, "cues": [cue(1)]}))
                worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
                worker.process(job)
                status = self.store.latest_ai_review(self.plan["id"])
                self.assertEqual((status["state"], status["result"]["errorCode"]), (state, code))
                self.assertNotIn(cue(1)["sourceText"], str(adapter.emit.call_args_list))
                self.store._connection.execute("DELETE FROM ai_review_jobs")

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
                                    assess=Mock(side_effect=[{1: verdict(1, "retry_cue")},
                                                             {1: verdict(1, "accept")}]))
        stage = self.root / "stage.srt"
        adapter = SimpleNamespace(
            inspect=Mock(return_value={"plan": self.plan, "cues": [original], "dialogue": 10, "structural": False}),
            can_repair=Mock(return_value=True), repair=Mock(return_value=(stage, {1}, [repaired])),
            commit=Mock(return_value="publish"), cleanup_stage=Mock(), emit=Mock())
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
            commit=Mock(return_value="manual"), emit=Mock())
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        self.assertEqual(worker.process(job), "manual")
        self.assertEqual(adapter.commit.call_args.args[3]["unresolvedCueIds"], [1])

    def test_outage_waits_and_human_action_supersedes(self):
        job = self.claim()
        evaluator = SimpleNamespace(settings=AISettings("http://mock", "model"),
                                    assess=Mock(side_effect=requests.ConnectionError()))
        adapter = SimpleNamespace(inspect=Mock(return_value={"plan": self.plan, "cues": [cue(1)]}),
                                  changed=Mock(), emit=Mock())
        worker = AIReviewWorker(self.store, evaluator, adapter, mode="auto", languages={"et"}, retry_limit=0)
        worker.process(job)
        state = self.store.latest_ai_review(self.plan["id"])
        self.assertEqual((state["state"], state["attempts"]), ("queued", 1))
        self.assertEqual(state["result"]["errorCode"], "ollama_connection")
        self.assertIn("next_retry=", str(adapter.emit.call_args_list))
        self.assertTrue(self.store.enqueue_ai_review(self.plan["id"], "model", POLICY_VERSION, "advisory"))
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
        evaluator = ReviewEvaluator(AISettings("http://mock", "model"),
                                    Mock(return_value=reply(verdict(1, "accept"))), get=loaded())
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
        self.assertEqual(self.store._fetchone("PRAGMA user_version")[0], 22)
        self.assertEqual(self.store.ai_triage_snapshot(self.plan["id"], self.source_hash, self.digest)[1]["model"], "old")
        self.assertIsNotNone(self.claim())
