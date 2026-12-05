"""Score human-labeled, held-out file outcomes without touching the library."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from .evaluator import POLICY_VERSION


def qualify(data):
    results = {}
    seen = set()
    series_splits = {}
    for row in data["files"]:
        identity = row["fileId"], row["targetLanguage"]
        if identity in seen or row["split"] not in {"tuning", "held_out", "validator_sample"}:
            raise ValueError("Invalid or duplicate file identity")
        seen.add(identity)
        if row["split"] != "validator_sample":
            prior = series_splits.setdefault(row["seriesId"], row["split"])
            if prior != row["split"]:
                raise ValueError("A series crosses the tuning and held-out split")
        if type(row["originalAcceptable"]) is not bool:
            raise ValueError("A human original-quality label is required")
        if row["outcome"] not in {"accepted", "manual"} or type(row["sentToWholeFileRetry"]) is not bool:
            raise ValueError("A terminal simulated recovery outcome is required")
        if row["outcome"] == "accepted" and type(row["publishedAcceptable"]) is not bool:
            raise ValueError("A human final-quality label is required for accepted files")
        if not math.isfinite(row["seconds"]) or row["seconds"] < 0:
            raise ValueError("Processing time must be finite and nonnegative")
    for language in ("et", "sv"):
        rows = [row for row in data["files"] if row["targetLanguage"] == language]
        held = [row for row in rows if row["split"] == "held_out"]
        sample = [row for row in rows if row["split"] == "validator_sample"]
        acceptable = sum(row["originalAcceptable"] for row in held)
        unnecessary = sum(row["originalAcceptable"] and row["sentToWholeFileRetry"] for row in held)
        false_accepts = sum(row["outcome"] == "accepted" and not row["publishedAcceptable"] for row in held)
        resolved = sum(row["outcome"] == "accepted" and row["publishedAcceptable"] for row in held)
        results[language] = {
            "qualified": (data["policy"] == POLICY_VERSION and bool(data["model"])
                          and len(held) >= 50 and len(held) - acceptable >= 20
                          and acceptable > 0 and not false_accepts
                          and resolved * 5 >= len(held) * 4 and unnecessary * 10 <= acceptable),
            "heldOut": len(held), "materiallyBad": len(held) - acceptable,
            "acceptable": acceptable, "falseAccepts": false_accepts, "automaticallyResolved": resolved,
            "unnecessaryWholeFileRetries": unnecessary, "seconds": sum(row["seconds"] for row in held),
            "validatorSampleSize": len(sample),
            "validatorSampleMaterialErrors": sum(not row["originalAcceptable"] for row in sample),
        }
    return {"model": data["model"], "policy": data["policy"], "languages": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument("--sample", type=Path, nargs=2, metavar=("SOURCE", "TARGET"))
    parser.add_argument("--source-language", default="en")
    parser.add_argument("--target-language", choices=("et", "sv"))
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    parser.add_argument("--ollama-model", default="qwen2.5:7b-instruct")
    args = parser.parse_args()
    if args.sample:
        if args.manifest or not args.target_language:
            parser.error("--sample requires --target-language and no manifest")
        print(json.dumps(sample_pair(*args.sample, args.source_language, args.target_language,
                                     args.ollama_url, args.ollama_model),
                         indent=2, ensure_ascii=False))
        return
    if not args.manifest:
        parser.error("provide a manifest or --sample")
    report = qualify(json.loads(args.manifest.read_text(encoding="utf-8")))
    print(json.dumps(report, indent=2))


def sample_pair(source, target, source_language, target_language, url, model):
    """Assess evenly spaced aligned dialogue in a previously validator-passing file."""
    from ..subtitles.foundation import parse_srt_cues
    from .ai_approval import AISettings
    from .evaluator import ReviewEvaluator
    from .recovery import ReviewRecovery

    original, source_errors = parse_srt_cues(source.read_text(encoding="utf-8-sig"))
    translated, target_errors = parse_srt_cues(target.read_text(encoding="utf-8-sig"))
    if (source_errors or target_errors or len(original) != len(translated)
            or any((left.number, left.timestamp) != (right.number, right.timestamp)
                   for left, right in zip(original, translated))):
        raise ValueError("Sampling requires aligned, structurally valid subtitles")
    dialogue = [cue.number for cue in original if cue.text]
    count = min(12, len(dialogue))
    selected = {dialogue[(2 * index + 1) * len(dialogue) // (2 * count)] for index in range(count)}
    settings = AISettings(url.rstrip("/"), model)
    cues = ReviewRecovery._evidence(original, translated, [], selected)
    verdicts = ReviewEvaluator(settings).assess(cues, source_language, target_language)
    return {"model": settings.model, "policy": POLICY_VERSION, "sampledCues": count,
            "dialogueCues": len(dialogue), "verdicts": list(verdicts.values())}


if __name__ == "__main__":
    main()
