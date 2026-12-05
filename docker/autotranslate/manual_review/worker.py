"""Own background assessment, bounded recovery, and escalation."""
from __future__ import annotations

import threading

import requests

from .evaluator import InvalidAssessment, POLICY_VERSION

ELIGIBLE_REASONS = {
    "unresolved_cues", "candidate_completeness", "retained candidate needs validation review",
    "end-of-cycle repair remained deferred",
}
# The app may waive these cue-level heuristics, never file-level validation.
WAIVABLE = {"copied_source", "ambiguous_copied_source", "excessive_lines", "cue_too_long", "abnormal_expansion"}


def choose_action(cues, verdicts, dialogue_count, *, structural=False):
    if structural:
        return "regenerate", set()
    rejected = {key for key, value in verdicts.items() if value["verdict"] == "retry_cue"}
    uncertain = {key for key, value in verdicts.items() if value["verdict"] == "uncertain"}
    mandatory = {cue["cueNumber"] for cue in cues if set(cue["rules"]) - WAIVABLE}
    repair = rejected | uncertain | mandatory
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
                                                     request_id=request_id)
        if (self.mode == "off" or plan.get("targetLanguage") not in {"et", "sv"}
                or plan.get("lastReason") not in ELIGIBLE_REASONS):
            return False
        return self.repository.enqueue_ai_review(plan_id, self.model, POLICY_VERSION,
                                                 self.intent_for(plan["targetLanguage"]))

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
                            cycle, self.model, POLICY_VERSION, self.mode, self.languages, ELIGIBLE_REASONS)
                    job = self.repository.claim_ai_review(self.model, POLICY_VERSION, automatic=self.mode != "off")
                if job:
                    self.process(job)
                    continue
            except (OSError, RuntimeError) as exc:
                self.adapter.emit(f"[AI REVIEW] Worker deferred: {type(exc).__name__}")
            self.stop_event.wait(2)

    def process(self, job):
        staged = None
        try:
            with self.shutdown_lock:
                if self.stop_event.is_set():
                    return None
                if not self.repository.ai_review_job_is_current(job):
                    return self.repository.finish_ai_review(job, "superseded", {})
                snapshot = self.adapter.inspect(job)
            plan = snapshot["plan"]
            cues = snapshot["cues"]
            stopped = self.stop_event.is_set
            verdicts = self.evaluator.assess(cues, plan["sourceLanguage"], plan["targetLanguage"],
                                            stopped=stopped)
            action, unresolved = choose_action(cues, verdicts, snapshot["dialogue"],
                                                structural=snapshot["structural"])
            if snapshot.get("already_valid") and not cues:
                action = "publish"
            automatic = job["intent"] == "auto" and self.intent_for(plan["targetLanguage"]) == "auto"
            answer = {"verdicts": list(verdicts.values()), "unresolvedCueIds": sorted(unresolved),
                      "proposedAction": action, "cueEvidence": cues}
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
                                                    stopped=stopped)
                    verdicts.update(checked)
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
                return self.adapter.commit(job, snapshot, action, answer, verdicts, staged, self.retry_limit)
        except requests.RequestException as exc:
            with self.shutdown_lock:
                if not self.stop_event.is_set():
                    status = getattr(exc.response, "status_code", None)
                    if status in {400, 404, 422}:
                        self.repository.finish_ai_review(job, "manual", {
                            "reason": "Ollama rejected the assessment configuration.",
                        })
                    else:
                        self.repository.retry_ai_review(job, "Ollama unavailable")
                    self.adapter.changed()
        except (InvalidAssessment, OSError, ValueError, RuntimeError) as exc:
            with self.shutdown_lock:
                if not self.stop_event.is_set():
                    self.adapter.emit(f"[AI REVIEW] Job {job['id']} needs attention: {type(exc).__name__}")
                    result = self.repository.finish_ai_review(job, "manual", {"reason": "AI assessment or recovery could not finish."})
                    self.adapter.changed()
                    return result
        finally:
            if staged is not None:
                with self.shutdown_lock:
                    if not self.stop_event.is_set():
                        self.adapter.cleanup_stage(staged)
