"""Summarize independent review evidence against the task weights in rubric.md."""
import argparse
import json
import re
from pathlib import Path

from .trial import STAGES

RUBRIC = Path(__file__).with_name("rubric.md")
TASK_ROW = re.compile(r"^\| ([A-Z]+-\d+)( ★)? \| ([FST]) \| (\d+) \|", re.MULTILINE)
TARGET_ROW = re.compile(
    r"^\| (First|Second|Third) shot \| 核心覆盖率 ≥(\d+)%，体验 ≥(\d+)", re.MULTILINE
)
EXPERIENCE = ("orientation", "independence", "evidence", "handoff", "scale")


def verified_scores(entries, applicable, maximum):
    if not isinstance(entries, dict) or set(entries) - set(applicable):
        raise ValueError("The review includes a task or dimension outside this delivery.")
    scores = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Include a score and evidence for {name}.")
        score = entry.get("score")
        evidence = entry.get("evidence")
        if type(score) is not int or not 0 <= score <= maximum:
            raise ValueError(f"Invalid score for {name}.")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError(f"Missing evidence for {name}.")
        scores[name] = score
    return scores


def assess(delivery, review, rubric):
    case, stage = review["case"], delivery["stage"]
    if review["version"] != delivery["version"]:
        raise ValueError("The review must identify the frozen release version.")
    active_stages = "FST"[:STAGES.index(stage) + 1]
    applicable = {
        name: (int(weight), bool(critical))
        for name, critical, introduced, weight in TASK_ROW.findall(rubric)
        if name.split("-")[0] == case and introduced in active_stages
    }
    if not applicable:
        raise ValueError("Choose a case from the rubric.")
    deferred = review.get("deferred", {})
    if not isinstance(deferred, dict) or set(deferred) - applicable.keys() or any(
            not isinstance(reason, str) or not reason.strip() for reason in deferred.values()):
        raise ValueError("A deferred task needs an applicable ID and a reason.")
    for name in deferred:
        applicable.pop(name)
    tasks = verified_scores(review["tasks"], applicable, 2)
    experience = verified_scores(review.get("experience", {}), EXPERIENCE, 4)
    possible = sum(weight for weight, _ in applicable.values())
    passed = sum(applicable[name][0] for name, score in tasks.items() if score == 2)
    unknown = [name for name in applicable if name not in tasks]
    unknown_weight = sum(applicable[name][0] for name in unknown)
    critical = [name for name, (_, flag) in applicable.items() if flag]
    failures = review.get("severe_failures", [])
    if not isinstance(failures, list) or any(not isinstance(item, str) or not item.strip() for item in failures):
        raise ValueError("Give an evidence description for each severe failure.")
    critical_failed = [name for name in critical if name in tasks and tasks[name] < 2]
    critical_unreviewed = [name for name in critical if name in unknown]
    missing_experience = [name for name in EXPERIENCE if name not in experience]
    experience_min = 5 * sum(experience.values())
    experience_max = experience_min + 20 * len(missing_experience)
    experience_total = experience_min if not missing_experience else None
    targets = {name.lower(): (int(core), int(ux)) for name, core, ux in TARGET_ROW.findall(rubric)}
    if stage not in targets:
        raise ValueError(f"The rubric is missing the target for {stage} shot.")
    core_target, experience_target = targets[stage]
    improvement = review.get("improvement")
    if improvement is not None and (not isinstance(improvement, str) or not improvement.strip()):
        raise ValueError("Describe how an actual interaction improved the work.")
    if (failures or critical_failed or 100 * (passed + unknown_weight) < possible * core_target
            or experience_max < experience_target):
        status = "not_met"
    elif (not possible or 100 * passed < possible * core_target or critical_unreviewed
          or experience_total is None or (stage == "first" and improvement is None)):
        status = "insufficient_evidence"
    else:
        status = "met"
    return {
        "case": case, "stage": stage, "version": delivery["version"],
        "core": {"passed_weight": passed, "applicable_weight": possible,
                 "unreviewed_weight": unknown_weight,
                 "coverage_range_pct": [round(100 * value / possible, 2)
                                        for value in (passed, passed + unknown_weight)] if possible else None},
        "partial_tasks": [name for name in applicable if tasks.get(name) == 1],
        "failed_tasks": [name for name in applicable if tasks.get(name) == 0],
        "unreviewed_tasks": unknown,
        "critical_failed": critical_failed,
        "critical_unreviewed": critical_unreviewed,
        "deferred": deferred, "severe_failures": failures,
        "experience": experience_total,
        "experience_range": [experience_min, experience_max],
        "unreviewed_experience": missing_experience,
        "improvement": improvement,
        "target": {"status": status, "core_pct": core_target, "experience": experience_target},
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("delivery", type=Path)
    cli.add_argument("review", type=Path)
    args = cli.parse_args()
    try:
        result = assess(json.loads(args.delivery.read_text()), json.loads(args.review.read_text()),
                        RUBRIC.read_text())
    except (KeyError, TypeError, ValueError) as exc:
        cli.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
