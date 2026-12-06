"""Adapters for the AI review coordinator's subtitle and recovery operations."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from ..composition import runtime
from ..subtitles.foundation import (
    SOURCE_FAILURE_RULES, cue_text_hash, parse_srt_cues, read_text_best_effort,
    target_language_for_code,
)
from ..subtitles.repair import repair_subtitle_file
from .worker import WAIVABLE


def cue_evidence(source, target, issues=()):
    return {
        "cueNumber": source.number, "timestamp": source.timestamp,
        "sourceText": source.text, "targetText": target.text,
        "sourceCueHash": cue_text_hash(source), "targetCueHash": cue_text_hash(target),
        "rules": sorted({issue.rule for issue in issues}),
    }


class ReviewRecovery:
    def __init__(self, service, validate):
        self.service = service
        self.repository = service.repository
        self.validate = validate
        self.emit = service.emit
        self.cycle = service.completed_cycle

    def changed(self):
        if self.service.on_change:
            self.service.on_change()

    def readable(self, *paths):
        for raw in paths:
            path, _ = self.service._managed_path(raw)
            if not path or not path.is_file():
                return False
            try:
                with path.open("rb") as handle:
                    if not handle.read(1):
                        return False
            except OSError:
                return False
        return True

    def inspect(self, job):
        plan = self.repository.manual_review_plan(job["plan_id"])
        source, _ = self.service._managed_path(job["source_path"])
        candidate, _ = self.service._managed_path(job["candidate_path"])
        target, _ = self.service._managed_path(plan["targetPath"])
        if not (source and candidate and target):
            raise ValueError("Review paths are unavailable")
        with runtime._artifact_access.hold(source, candidate, target):
            if self.service.hash_file(source) != job["source_hash"] or self.service.hash_file(candidate) != job["candidate_hash"]:
                raise ValueError("Review evidence changed")
            destination = self.service.hash_file(target)
            job["destination_hash"] = self.repository.snapshot_ai_destination(job, destination)
            if destination != job["destination_hash"]:
                raise ValueError("Publication destination changed during review")
            result = self.validate(plan, source, candidate, runtime._find_sidecar_video(target))
            if result.report is None:
                raise ValueError("Subtitle validation is unavailable")
            rules = {issue.rule for issue in result.report.issues}
            originals, errors = parse_srt_cues(read_text_best_effort(source) or "")
            translated, target_errors = parse_srt_cues(read_text_best_effort(candidate) or "")
            if errors or not originals or rules & SOURCE_FAILURE_RULES:
                raise ValueError("Source subtitle needs attention")
            structural = bool(target_errors or len(originals) != len(translated) or any(
                left.number != right.number or left.timestamp != right.timestamp
                for left, right in zip(originals, translated)))
            structural |= bool(rules & {"target_file_invalid", "undersized_subtitle", "target_structure"})
            cues = [] if structural else self._evidence(originals, translated, result.report.issues)
            if len(cues) > 250:
                raise ValueError("Too many flagged cues for a bounded AI assessment")
            return dict(plan=plan, source=source, candidate=candidate, target=target, cues=cues,
                        structural=structural, already_valid=result.valid,
                        approval_revision=self.repository.name_approval_snapshot(plan)["revision"],
                        dialogue=sum(bool(cue.text) for cue in originals))

    @staticmethod
    def _evidence(originals, translated, issues, selected=None):
        by_index = {}
        for issue in issues:
            if issue.cue_index is not None:
                by_index.setdefault(issue.cue_index, []).append(issue)
        cues = []
        for index, (original, candidate) in enumerate(zip(originals, translated)):
            if (selected is None and index not in by_index) or (selected is not None and original.number not in selected):
                continue
            cue = cue_evidence(original, candidate, by_index.get(index, ()))
            neighbors = range(max(0, index - 5), min(len(originals), index + 6))
            cue["context"] = [
                {**cue_evidence(originals[j], translated[j]), "offset": j - index}
                for j in neighbors if j != index
            ]
            cues.append(cue)
        return cues

    @staticmethod
    def _approvals(cues, verdicts):
        return [{
            **{key: cue[key] for key in ("cueNumber", "timestamp", "sourceCueHash", "targetCueHash")},
            "findings": sorted(set(cue["rules"]) & WAIVABLE),
        } for cue in cues if verdicts.get(cue["cueNumber"], {}).get("verdict") == "accept"
            and set(cue["rules"]) <= WAIVABLE]

    def repair(self, job, snapshot, selected, stopped):
        from ..services.cue_repair import CueRepairProvider
        plan, source, candidate = (snapshot[key] for key in ("plan", "source", "candidate"))
        with runtime._artifact_access.hold(candidate):
            if self.service.hash_file(candidate) != job["candidate_hash"]:
                raise ValueError("Candidate changed before repair")
            stage = self._retain(candidate)
        token = runtime._shared_capacity.reserve_repair()
        try:
            if token is None or stopped() or not runtime._shared_capacity.start_repair(token):
                raise InterruptedError("Repair worker is stopping")
            provider = CueRepairProvider(runtime.lingarr_translate_line, self.repository, plan,
                                         runtime._VALIDATION_CONFIG_FINGERPRINT, cancelled=stopped)
            result = repair_subtitle_file(
                source, stage, runtime._get_cleanup_detector(),
                target_language_for_code(plan["targetLanguage"]), provider,
                target_lang=plan["targetLanguage"], max_attempts=1,
                context_lines=runtime.CLEANUP_REPAIR_CONTEXT_LINES,
                cancellation_requested=stopped,
                attempt_logger=lambda event: provider.on_attempt(event) if not stopped() else None,
                selected_cue_numbers=frozenset(selected), **runtime._validation_kwargs(plan))
            if result.partial_raw is not None:
                stage.write_text(result.partial_raw, encoding="utf-8", newline="")
            if not (result.success or result.partial_raw is not None):
                return stage, set(), []
            changed = set(result.repaired_cues)
            originals, _ = parse_srt_cues(read_text_best_effort(source) or "")
            translated, _ = parse_srt_cues(read_text_best_effort(stage) or "")
            return stage, changed, self._evidence(originals, translated, result.report.issues, changed)
        except Exception:
            self.cleanup_stage(stage)
            raise
        finally:
            if token is not None:
                runtime._shared_capacity.release(token)

    @staticmethod
    def can_repair():
        return runtime.CLEANUP_REPAIR_ENABLED

    def _retain(self, path):
        directory = self.repository.path.parent / "recovery"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, prefix="ai-review-", suffix=".srt", delete=False) as file:
            stage = Path(file.name)
            try:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, file)
                file.flush()
                os.fsync(file.fileno())
            except OSError:
                file.close()
                stage.unlink(missing_ok=True)
                raise
        return stage

    def cleanup_stage(self, path):
        if path not in self.repository.protected_artifact_paths():
            path.unlink(missing_ok=True)

    def commit(self, job, snapshot, action, answer, verdicts, staged, retry_limit):
        plan, source, candidate, target = (snapshot[key] for key in ("plan", "source", "candidate", "target"))
        retained = None
        with runtime._target_repair_lock(target), runtime._artifact_access.hold(source, candidate, target), self.repository.approval_guard():
            if (self.service.hash_file(source) != job["source_hash"]
                    or self.service.hash_file(candidate) != job["candidate_hash"]
                    or self.service.hash_file(target) != job["destination_hash"]
                    or self.repository.name_approval_snapshot(plan)["revision"] != snapshot["approval_revision"]
                    or not self.repository.ai_review_job_is_current(job)):
                return self.repository.finish_ai_review(job, "superseded", answer)
            if action == "regenerate" and job["destination_hash"] is not None:
                action = "manual"
                answer["reason"] = "A subtitle already occupies the destination and needs review."
            if action == "publish":
                accepted = self._approvals(snapshot["cues"], verdicts)
                validation = self.validate(plan, source, staged or candidate,
                                           runtime._find_sidecar_video(target), ai_approvals=accepted)
                if validation.valid:
                    staged = staged or self._retain(candidate)
                    payload = dict(sourceLanguage=plan["sourceLanguage"], targetLanguage=plan["targetLanguage"],
                                   origin="lingarr", operation="ai_review", identity={"id": plan["id"]},
                                   aiApprovals=accepted, aiModel=job["model"], aiPolicy=job["policy"],
                                   approvalRevision=snapshot["approval_revision"],
                                   humanRevision=job["human_revision"],
                                   validationFingerprint=runtime._VALIDATION_CONFIG_FINGERPRINT)
                    retained = (staged, self.service.hash_file(staged), job["destination_hash"], payload)
                else:
                    action = "manual"
                    answer["reason"] = validation.reason_code
                    answer["unresolvedCueIds"] = sorted({
                        issue.cue_number for issue in validation.report.issues if issue.cue_number is not None
                    }) if validation.report else []
            if action == "manual" and staged and answer.get("repairedCueIds"):
                accepted = {number for number, result in verdicts.items() if result["verdict"] == "accept"}
                if set(answer["repairedCueIds"]) <= accepted:
                    retained = (staged, self.service.hash_file(staged), job["destination_hash"], {})
            try:
                outcome = self.repository.finish_ai_review(job, action, answer, cycle=self.cycle(),
                                                           retry_limit=retry_limit, retained=retained)
            finally:
                if staged:
                    self.cleanup_stage(staged)
        self.changed()
        return outcome
