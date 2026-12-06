"""Own background assessment, bounded recovery, and escalation."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import requests

from .evaluator import InvalidAssessment, ModelNotReady, POLICY_VERSION

ELIGIBLE_REASONS = {
    "unresolved_cues", "candidate_completeness", "retained candidate needs validation review",
    "end-of-cycle repair remained deferred",
    "end-of-cycle repair finished with quarantined",
}
ELIGIBILITY = ({"retained_validation_candidate"}, ELIGIBLE_REASONS)
# The app may waive these cue-level heuristics, never file-level validation.
WAIVABLE = {"copied_source", "ambiguous_copied_source", "excessive_lines", "cue_too_long", "abnormal_expansion"}


def choose_action(cues, verdicts, dialogue_count, *, structural=False):
    if any(value.get("incomplete") for value in verdicts.values()):
        return "manual", {key for key, value in verdicts.items() if value["verdict"] != "accept"}
    if structural:
        return "regenerate", set()
    rejected = {key for key, value in verdicts.items() if value["verdict"] == "retry_cue"}
    uncertain = {key for key, value in verdicts.items() if value["verdict"] == "uncertain"}
    mandatory = {cue["cueNumber"] for cue in cues if set(cue["rules"]) - WAIVABLE}
    repair = rejected | mandatory
    if uncertain:
        return "manual", repair | uncertain
    limit = min(5, dialogue_count // 10)
    if len(rejected | mandatory) > limit:
        return "regenerate", repair
    if repair:
        return ("repair" if len(cues) <= limit else "manual"), repair
    return ("publish" if cues else "manual"), repair


class AIReviewWorker:
    def __init__(self, repository, evaluator, adapter, *, mode, languages, retry_limit):
        self.repository = repository
        self.evaluator = evaluator
        self.adapter = adapter
        self.mode = mode
        self.languages = languages
        self.retry_limit = retry_limit
        self.stop_event = threading.Event()
        self.thread = None
        self.shutdown_lock = threading.Lock()

    @property
    def model(self):
        return self.evaluator.settings.model

    def intent_for(self, language):
        return "auto" if self.mode == "auto" and language in self.languages else "shadow"

    def enqueue(self, plan_id, *, request_id=None):
        plan = self.repository.manual_review_plan(plan_id)
        if not plan:
            return False
        if request_id is not None:
            return self.repository.enqueue_ai_review(plan_id, self.model, POLICY_VERSION, "advisory",
                                                     request_id=request_id, readable=self.adapter.readable,
                                                     expected_revision=plan["updatedAt"])
        if self.mode == "off" or plan.get("targetLanguage") not in {"et", "sv"}:
            return False
        return self.repository.enqueue_ai_review(plan_id, self.model, POLICY_VERSION,
                                                 self.intent_for(plan["targetLanguage"]),
                                                 eligibility=ELIGIBILITY, readable=self.adapter.readable,
                                                 expected_revision=plan["updatedAt"])

    def start(self):
        self.repository.recover_ai_review_jobs(self.model, POLICY_VERSION, self.mode, self.languages)
        self.thread = threading.Thread(target=self._run, name="ai-review", daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        # No model or provider call holds this lock. It protects the final DB write.
        with self.shutdown_lock:
            pass

    def _run(self):
        while not self.stop_event.is_set():
            try:
                with self.shutdown_lock:
                    if self.stop_event.is_set():
                        return
                    cycle = self.adapter.cycle()
                    if self.mode != "off":
                        self.repository.admit_ai_review_backlog(
                            cycle, self.model, POLICY_VERSION, self.mode, self.languages, ELIGIBILITY,
                            self.adapter.readable)
                    job = self.repository.claim_ai_review(self.model, POLICY_VERSION, automatic=self.mode != "off")
                if job:
                    self.process(job)
                    continue
            except (OSError, RuntimeError) as exc:
                self.adapter.emit(f"[AI REVIEW] Worker deferred: {type(exc).__name__}")
            self.stop_event.wait(2)

    def process(self, job):
        staged = None
        started = time.monotonic()

        def report(message):
            self.adapter.emit(f"[AI REVIEW] review={job['plan_id']} job={job['id']} model={self.model} {message}")

        def finish(outcome):
            report(f"outcome={outcome} elapsed={time.monotonic()-started:.2f}s")
            return outcome

        try:
            report(f"stage=assessment outcome=started intent={job['intent']}")
            with self.shutdown_lock:
                if self.stop_event.is_set():
                    return None
                if not self.repository.ai_review_job_is_current(job):
                    return finish(self.repository.finish_ai_review(job, "superseded", {}))
                snapshot = self.adapter.inspect(job)
            plan = snapshot["plan"]
            cues = snapshot["cues"]
            stopped = self.stop_event.is_set
            verdicts = self.evaluator.assess(cues, plan["sourceLanguage"], plan["targetLanguage"],
                                            stopped=stopped, report=report)
            action, unresolved = choose_action(cues, verdicts, snapshot["dialogue"],
                                                structural=snapshot["structural"])
            if snapshot.get("already_valid") and not cues:
                action = "publish"
            automatic = job["intent"] == "auto" and self.intent_for(plan["targetLanguage"]) == "auto"
            answer = {"verdicts": list(verdicts.values()), "unresolvedCueIds": sorted(unresolved),
                      "proposedAction": action, "cueEvidence": cues}
            if any(value.get("incomplete") for value in verdicts.values()):
                answer.update(reason="Ollama did not complete a valid bounded assessment.",
                              errorCode="ollama_invalid_output")
            if not automatic:
                action = "advisory" if job["intent"] == "advisory" else "shadow"
            elif action == "repair" and not self.adapter.can_repair():
                action = "manual"
                answer["reason"] = "Cue repair is disabled."
            elif action == "repair":
                with self.shutdown_lock:
                    if stopped():
                        return None
                    can_start = self.repository.begin_ai_cue_repair(job)
                action = "manual"
                if can_start:
                    staged, changed, repaired_cues = self.adapter.repair(job, snapshot, unresolved, stopped)
                    checked = self.evaluator.assess(repaired_cues, plan["sourceLanguage"], plan["targetLanguage"],
                                                    stopped=stopped, report=report)
                    verdicts.update(checked)
                    if any(value.get("incomplete") for value in checked.values()):
                        answer.update(reason="Ollama did not complete a valid bounded assessment.",
                                      errorCode="ollama_invalid_output")
                    unresolved -= {key for key in changed if key in checked and checked[key]["verdict"] == "accept"}
                    answer.update(verdicts=list(verdicts.values()), unresolvedCueIds=sorted(unresolved),
                                  repairedCueIds=sorted(changed))
                    snapshot["cues"] = repaired_cues + [cue for cue in cues if cue["cueNumber"] not in changed]
                    answer["cueEvidence"] = snapshot["cues"]
                    action = "manual" if unresolved else "publish"
                else:
                    answer["reason"] = "The one automatic cue repair round has already been attempted."
            with self.shutdown_lock:
                if stopped():
                    return None
                return finish(self.adapter.commit(job, snapshot, action, answer, verdicts, staged, self.retry_limit))
        except (requests.RequestException, ModelNotReady) as exc:
            with self.shutdown_lock:
                if not self.stop_event.is_set():
                    status = getattr(exc.response, "status_code", None)
                    if status is not None and 400 <= status < 500 and status not in {408, 429}:
                        finish(self.repository.finish_ai_review(job, "manual", {
                            "reason": "Ollama rejected the assessment configuration.",
                            "errorCode": "ollama_configuration",
                        }))
                    else:
                        if isinstance(exc, ModelNotReady):
                            code, reason = "ollama_model_not_ready", str(exc)
                        elif isinstance(exc, requests.ReadTimeout) or status == 408:
                            code, reason = "ollama_read_timeout", "Ollama response timed out."
                        elif status is not None:
                            code, reason = "ollama_http_error", f"Ollama returned HTTP {status}."
                        else:
                            code, reason = "ollama_connection", "Could not connect to Ollama."
                        due = self.repository.retry_ai_review(job, reason, error_code=code)
                        report(f"stage=backoff error={code} exception={type(exc).__name__} http={status} "
                               f"next_retry={datetime.fromtimestamp(due, timezone.utc).isoformat()} "
                               f"elapsed={time.monotonic()-started:.2f}s")
                    self.adapter.changed()
        except (InvalidAssessment, OSError, ValueError, RuntimeError) as exc:
            with self.shutdown_lock:
                if not self.stop_event.is_set():
                    report(f"stage=assessment error={type(exc).__name__}")
                    detail = ({"reason": str(exc), "errorCode": "ollama_invalid_output"}
                              if isinstance(exc, InvalidAssessment) else
                              {"reason": "AI assessment or recovery could not finish."})
                    result = self.repository.finish_ai_review(job, "manual", detail)
                    self.adapter.changed()
                    return finish(result)
        finally:
            if staged is not None:
                with self.shutdown_lock:
                    if not self.stop_event.is_set():
                        self.adapter.cleanup_stage(staged)
