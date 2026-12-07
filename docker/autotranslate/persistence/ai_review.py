"""SQLite queue and atomic recovery transitions for automated review."""
from __future__ import annotations

import json
import time


class AIReviewRepositoryMixin:
    def mark_ai_review_eligible(self, plan_id, revision, reason_code):
        with self._transaction() as db:
            db.execute("""
                INSERT INTO ai_review_eligibility(plan_id,plan_revision,reason_code)
                SELECT id,updated_at,? FROM retry_plans WHERE id=? AND updated_at=?
                  AND state='regeneration_waiting' AND last_deferral_class='manual_review'
                ON CONFLICT(plan_id) DO UPDATE SET plan_revision=excluded.plan_revision,
                    reason_code=excluded.reason_code
            """, (reason_code, plan_id, revision))

    def enqueue_ai_review(self, plan_id, model, policy, intent, *, request_id=None, backlog=False,
                          eligibility=None, readable=None, expected_revision=None):
        now = time.time()
        with self._transaction() as db:
            row = db.execute("SELECT * FROM retry_plans WHERE id=?", (plan_id,)).fetchone()
            if not row or not self._is_manual_hold(row) or not all(
                row[key] for key in ("source_path", "artifact_path", "source_hash", "failed_output_hash")
            ):
                return False
            if expected_revision is not None and row["updated_at"] != expected_revision:
                return False
            if eligibility is not None:
                codes, legacy_reasons = eligibility
                marker = db.execute("""SELECT reason_code FROM ai_review_eligibility
                    WHERE plan_id=? AND plan_revision=?""", (plan_id, row["updated_at"])).fetchone()
                if (row["failure_class"] == "source_problem" or
                        (marker[0] not in codes if marker else row["last_reason"] not in legacy_reasons)):
                    return False
                if db.execute("""SELECT 1 FROM subtitle_publications WHERE target_path=?
                    AND state='manual_review' AND failure_count>=3""", (row["target_path"],)).fetchone():
                    return False
            if readable is not None and not readable(row["source_path"], row["artifact_path"]):
                return False
            if request_id is not None:
                previous = db.execute("SELECT * FROM ai_review_jobs WHERE request_id=?", (request_id,)).fetchone()
                if previous:
                    return (previous["plan_id"], previous["plan_revision"], previous["intent"]) == (
                        plan_id, row["updated_at"], intent)
            revision = self.cue_decision_snapshot({"id": plan_id})
            if intent != "advisory" and revision["revision"]:
                return False
            if intent != "advisory" and db.execute("""
                SELECT 1 FROM ai_review_jobs WHERE plan_id=? AND source_hash=?
                AND (candidate_hash=? OR json_extract(result_json,'$.reviewCandidateHash')=?)
                AND model=? AND policy=? AND intent=? AND state='done' AND action<>'superseded'
            """, (plan_id, row["source_hash"], row["failed_output_hash"], row["failed_output_hash"],
                  model, policy, intent)).fetchone():
                return False
            db.execute("""
                INSERT OR IGNORE INTO ai_review_jobs(
                    plan_id, source_hash, candidate_hash, source_path, candidate_path,
                    model, policy, intent, plan_revision, human_revision, request_id,
                    created_at, updated_at, due_at, backlog)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (plan_id, row["source_hash"], row["failed_output_hash"], row["source_path"],
                  row["artifact_path"], model, policy, intent, row["updated_at"], revision["revision"],
                  request_id, now, now, now, int(backlog)))
            return bool(db.execute("""
                SELECT 1 FROM ai_review_jobs WHERE plan_id=? AND model=? AND policy=?
                  AND intent=? AND plan_revision=?
            """, (plan_id, model, policy, intent, row["updated_at"])).fetchone())

    def admit_ai_review_backlog(self, cycle, model, policy, mode, languages, eligibility, readable):
        codes, legacy_reasons = eligibility
        with self._transaction() as db:
            if not db.execute("INSERT OR IGNORE INTO ai_review_backlog_cycle VALUES(?)", (cycle,)).rowcount:
                return
            db.execute("DELETE FROM ai_review_backlog_cycle WHERE cycle < ?", (cycle,))
            rows = db.execute("""
                SELECT p.id,p.target_language FROM retry_plans p
                WHERE p.last_deferral_class='manual_review' AND p.state='regeneration_waiting'
                  AND p.artifact_path IS NOT NULL AND p.source_path IS NOT NULL
                  AND p.target_language IN ('et','sv')
                  AND p.failure_class<>'source_problem'
                  AND (EXISTS (SELECT 1 FROM ai_review_eligibility e WHERE e.plan_id=p.id
                               AND e.plan_revision=p.updated_at AND e.reason_code IN (SELECT value FROM json_each(?)))
                       OR (NOT EXISTS (SELECT 1 FROM ai_review_eligibility e WHERE e.plan_id=p.id
                                       AND e.plan_revision=p.updated_at)
                           AND p.last_reason IN (SELECT value FROM json_each(?))))
                  AND NOT EXISTS (SELECT 1 FROM manual_review_decision_scopes h WHERE h.retry_plan_id=p.id)
                  AND NOT EXISTS (SELECT 1 FROM ai_review_jobs j WHERE j.plan_id=p.id
                      AND j.source_hash=p.source_hash AND (j.candidate_hash=p.failed_output_hash OR
                          json_extract(j.result_json,'$.reviewCandidateHash')=p.failed_output_hash)
                      AND (j.plan_revision=p.updated_at OR (j.state='done' AND j.action<>'superseded'))
                      AND j.model=? AND j.policy=?
                      AND j.intent=CASE WHEN ?='auto' AND p.target_language IN
                          (SELECT value FROM json_each(?)) THEN 'auto' ELSE 'shadow' END)
                ORDER BY p.updated_at ASC
            """, (json.dumps(sorted(codes)), json.dumps(sorted(legacy_reasons)), model, policy, mode,
                  json.dumps(sorted(languages)))).fetchall()
            admitted = 0
            for row in rows:
                intent = "auto" if mode == "auto" and row["target_language"] in languages else "shadow"
                admitted += int(self.enqueue_ai_review(row["id"], model, policy, intent, backlog=True,
                                                      eligibility=eligibility, readable=readable))
                if admitted >= 5:
                    break

    def recover_ai_review_jobs(self, model=None, policy=None, mode="off", languages=()):
        with self._transaction() as db:
            db.execute("UPDATE ai_review_jobs SET state='queued' WHERE state='active'")
            if model is not None:
                db.execute("""UPDATE OR IGNORE ai_review_jobs SET policy=?, due_at=?
                    WHERE state='queued' AND intent='advisory' AND model=?
                      AND policy IN ('subtitle-review-v1', 'subtitle-review-v2', 'subtitle-review-v3')""",
                           (policy, time.time(), model))
                db.execute("""
                    UPDATE ai_review_jobs SET state='done', action='superseded'
                    WHERE state='queued' AND (model<>? OR policy<>? OR (intent='auto' AND
                        (?<>'auto' OR NOT EXISTS (SELECT 1 FROM retry_plans p
                           WHERE p.id=plan_id AND p.target_language IN (SELECT value FROM json_each(?))))))
                """, (model, policy, mode, json.dumps(sorted(languages))))
                db.execute("""
                    UPDATE retry_plans SET last_deferral_class='manual_review',
                        last_reason='Automatic retranslation paused by AI review configuration'
                    WHERE state='regeneration_waiting' AND last_deferral_class='ai_regeneration'
                      AND (?<>'auto' OR target_language NOT IN (SELECT value FROM json_each(?))
                           OR NOT EXISTS (SELECT 1 FROM ai_review_jobs j WHERE j.plan_id=retry_plans.id
                               AND j.action='regenerate' AND j.source_hash=retry_plans.source_hash
                               AND j.candidate_hash=retry_plans.failed_output_hash AND j.model=? AND j.policy=?))
                """, (mode, json.dumps(sorted(languages)), model, policy))
                db.execute("""
                    INSERT OR IGNORE INTO recovery_review_holds(retry_plan_id,policy_key)
                    SELECT id,'ai-review-paused' FROM retry_plans
                    WHERE last_deferral_class='manual_review'
                      AND last_reason='Automatic retranslation paused by AI review configuration'
                """)

    def claim_ai_review(self, model, policy, *, automatic):
        with self._transaction() as db:
            row = db.execute("""
                SELECT * FROM ai_review_jobs WHERE state='queued' AND due_at<=?
                  AND model=? AND policy=? AND (? OR intent='advisory')
                  AND NOT EXISTS (SELECT 1 FROM ai_review_jobs waiting WHERE waiting.state='queued'
                    AND waiting.model=? AND waiting.policy=?
                    AND json_extract(waiting.result_json,'$.cooldownUntil')>?)
                ORDER BY backlog, CASE intent WHEN 'advisory' THEN 0 WHEN 'auto' THEN 1 ELSE 2 END,
                         created_at, id LIMIT 1
            """, (time.time(), model, policy, int(automatic), model, policy, time.time())).fetchone()
            if row:
                db.execute("UPDATE ai_review_jobs SET state='active', updated_at=? WHERE id=?",
                           (time.time(), row["id"]))
                return dict(row)
        return None

    def retry_ai_review(self, job, reason, *, error_code="ollama_connection"):
        now = time.time()
        delay = min(900, 15 * 2 ** min(job["attempts"], 6))
        due = now + delay
        details = {"reason": reason, "errorCode": error_code, "nextRetryAt": due,
                   "cooldownUntil": now + min(60, delay)}
        with self._transaction() as db:
            db.execute("""
                UPDATE ai_review_jobs SET state='queued', updated_at=?, due_at=?, attempts=attempts+1,
                    action=?, result_json=? WHERE id=? AND state='active'
            """, (now, due, reason, json.dumps(details), job["id"]))
        return due

    def snapshot_ai_destination(self, job, digest):
        with self._transaction() as db:
            db.execute("""UPDATE ai_review_jobs SET destination_hash=?, destination_snapshotted=1
                WHERE id=? AND state='active' AND destination_snapshotted=0""", (digest, job["id"]))
            return db.execute("SELECT destination_hash FROM ai_review_jobs WHERE id=?", (job["id"],)).fetchone()[0]

    def begin_ai_cue_repair(self, job):
        with self._transaction() as db:
            return bool(self.ai_review_job_is_current(job) and db.execute("""
                UPDATE ai_review_jobs SET repair_started=1
                WHERE id=? AND state='active' AND repair_started=0
            """, (job["id"],)).rowcount)

    def ai_review_job_is_current(self, job):
        with self._lock:
            row = self._connection.execute("SELECT * FROM retry_plans WHERE id=?",
                                           (job["plan_id"],)).fetchone()
            return bool(row and self._is_manual_hold(row)
                        and row["updated_at"] == job["plan_revision"]
                        and row["source_hash"] == job["source_hash"]
                        and row["failed_output_hash"] == job["candidate_hash"]
                        and self.cue_decision_snapshot({"id": job["plan_id"]})["revision"] == job["human_revision"])

    def finish_ai_review(self, job, action, result, *, cycle=0, retry_limit=0, retained=None):
        now = time.time()
        with self._transaction() as db:
            row = db.execute("SELECT * FROM retry_plans WHERE id=?", (job["plan_id"],)).fetchone()
            if not db.execute("SELECT 1 FROM ai_review_jobs WHERE id=? AND state='active'",
                              (job["id"],)).fetchone():
                return "superseded"
            if not self.ai_review_job_is_current(job):
                action = "superseded"
            if action in {"publish", "regenerate"} and db.execute("""
                SELECT 1 FROM subtitle_publications WHERE target_path=?
                AND state IN ('pending','published','manual_review')
                AND (candidate_hash<>? OR state='published')
            """, (row["target_path"], job["candidate_hash"])).fetchone():
                action = "superseded"
            if action == "regenerate":
                key = (row["item_type"], row["item_id"], row["target_language"], row["source_hash"])
                used = db.execute("""
                    SELECT COUNT(*) FROM ai_review_retranslations
                    WHERE item_type=? AND item_id=? AND target_language=? AND source_hash=?
                """, key).fetchone()[0]
                if used >= 2 or (retry_limit and row["attempt_count"] >= retry_limit):
                    action = "retry_budget_exhausted"
                else:
                    db.execute("INSERT INTO ai_review_retranslations VALUES(?,?,?,?,?)", (job["id"], *key))
                    db.execute("""UPDATE subtitle_publications SET state='superseded', updated_at=?
                        WHERE target_path=? AND candidate_hash=? AND state IN ('manual_review','pending')""",
                               (now, row["target_path"], job["candidate_hash"]))
                    db.execute("""UPDATE retry_plans SET state='regeneration_waiting',
                        eligible_completed_cycle=?, last_deferral_class='ai_regeneration', final_outcome=NULL,
                        claim_owner=NULL, claimed_at=NULL, submission_attempt_id=NULL,
                        last_reason='AI review queued a fresh translation', updated_at=? WHERE id=?""",
                               (cycle, now, row["id"]))
                    db.execute("DELETE FROM recovery_review_holds WHERE retry_plan_id=?", (row["id"],))
            if action == "publish" and db.execute("""
                SELECT 1 FROM ai_review_jobs WHERE plan_id=? AND candidate_hash=? AND action='regenerate'
            """, (job["plan_id"], retained[1])).fetchone():
                action = "manual"
                result["reason"] = "This exact candidate was previously rejected for full retranslation."
                retained = None
            if action == "publish":
                path, digest, destination_hash, payload = retained
                db.execute("""UPDATE subtitle_publications SET state='superseded', updated_at=?
                    WHERE target_path=? AND candidate_hash=? AND state IN ('manual_review','pending')""",
                           (now, row["target_path"], job["candidate_hash"]))
                db.execute("""INSERT INTO subtitle_publications(
                    target_path,candidate_path,candidate_hash,source_path,source_hash,
                    expected_target_hash,payload_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                           (row["target_path"], str(path), digest, row["source_path"], row["source_hash"],
                            destination_hash, json.dumps(payload), now, now))
                db.execute("""UPDATE retry_plans SET last_deferral_class='publication_pending',
                    last_reason='AI review queued a validated candidate', updated_at=? WHERE id=?""",
                           (now, row["id"]))
                db.execute("DELETE FROM recovery_review_holds WHERE retry_plan_id=?", (row["id"],))
            if action == "manual" and retained:
                path, digest, _, _ = retained
                db.execute("""UPDATE subtitle_publications SET state='superseded', updated_at=?
                    WHERE target_path=? AND candidate_hash=? AND state IN ('manual_review','pending')""",
                           (now, row["target_path"], job["candidate_hash"]))
                db.execute("UPDATE retry_plans SET artifact_path=?, failed_output_hash=? WHERE id=?",
                           (str(path), digest, row["id"]))
                result["reviewCandidateHash"] = digest
            if action != "superseded":
                self._insert_manual_action(db, row["id"], "ai_review", action, "automated_review",
                    {"jobId": job["id"], "unresolvedCueIds": result.get("unresolvedCueIds", [])}, now)
            db.execute("""UPDATE ai_review_jobs SET state='done', action=?, result_json=?, updated_at=?
                WHERE id=? AND state='active'""", (action, json.dumps(result), now, job["id"]))
            return action

    def latest_ai_review(self, plan_id, candidate_hash=None):
        with self._lock:
            row = self._connection.execute("""
                SELECT id,state,action,attempts,model,intent,result_json,created_at
                FROM ai_review_jobs WHERE plan_id=? AND (? IS NULL OR candidate_hash=?
                    OR json_extract(result_json,'$.reviewCandidateHash')=?)
                ORDER BY id DESC LIMIT 1
            """, (plan_id, candidate_hash, candidate_hash, candidate_hash)).fetchone()
        if not row:
            return None
        job = dict(row)
        result = json.loads(job.pop("result_json"))
        result.pop("cueEvidence", None)
        result.pop("cooldownUntil", None)
        return {**job, "result": result}

    def ai_review_active(self, plan):
        return bool(self._fetchone("""
            SELECT 1 FROM ai_review_jobs WHERE plan_id=? AND plan_revision=?
            AND intent='auto' AND state IN ('queued','active')
        """, (plan["id"], plan["updatedAt"])))

    def rejected_ai_candidate_hashes(self, plan_id):
        with self._lock:
            return {row[0] for row in self._connection.execute("""
                SELECT candidate_hash FROM ai_review_jobs WHERE plan_id=? AND action='regenerate'
            """, (plan_id,))}

    def ai_review_validation_findings(self, target, source_hash, candidate_hash, model, policy, fingerprint):
        from .common import _path_key
        if not source_hash or not candidate_hash:
            return ()
        with self._lock:
            row = self._connection.execute("""
                SELECT payload_json FROM subtitle_publications
                WHERE target_path=?
                  AND source_hash=? AND candidate_hash=? AND state IN ('published','completed')
                  AND json_extract(payload_json,'$.operation')='ai_review'
                ORDER BY id DESC LIMIT 1
            """, (_path_key(target), source_hash, candidate_hash)).fetchone()
        if not row:
            return ()
        payload = json.loads(row["payload_json"])
        # Completed publications retain the evidence that was valid when they were
        # published. Pending publication still requires the current evaluator policy.
        publication_policy = payload.get("aiPolicy")
        known_history = policy == "subtitle-review-v4" and publication_policy in {
            "subtitle-review-v1", "subtitle-review-v2", "subtitle-review-v3",
        }
        if (payload.get("aiModel") == model and payload.get("validationFingerprint") == fingerprint
                and (publication_policy == policy or known_history)):
            return tuple(payload.get("aiApprovals", []))
        return ()

    def ai_review_diagnostics(self):
        with self._lock:
            row = self._connection.execute("""
                SELECT COUNT(*) AS eligible, SUM(action IN ('manual','retry_budget_exhausted')) AS manual,
                       SUM(action='regenerate') AS retranslations,
                       MIN(CASE WHEN state IN ('queued','active') THEN created_at END) AS oldest,
                       (SELECT COUNT(*) FROM ai_review_jobs wait
                           WHERE wait.state='queued' AND (wait.action='Ollama unavailable'
                               OR json_extract(wait.result_json,'$.nextRetryAt') IS NOT NULL)) AS service_waiting,
                       SUM(EXISTS (SELECT 1 FROM manual_review_actions a
                           WHERE a.retry_plan_id=ai_review_jobs.plan_id AND a.created_at>ai_review_jobs.updated_at
                           AND a.action IN ('approve_cue','retry_cue','queue_retry','recheck','dismiss'))) AS overrides
                FROM ai_review_jobs WHERE intent='auto' AND COALESCE(action,'')<>'superseded'
            """).fetchone()
        return {"eligibleJobs": row["eligible"], "manualJobs": row["manual"] or 0,
                "manualPer100": round(100 * (row["manual"] or 0) / row["eligible"], 1) if row["eligible"] else 0,
                "retranslations": row["retranslations"] or 0,
                "operatorFollowups": row["overrides"] or 0,
                "oldestPendingSeconds": max(0, int(time.time() - row["oldest"])) if row["oldest"] else 0,
                "ollamaWaiting": row["service_waiting"] or 0}
