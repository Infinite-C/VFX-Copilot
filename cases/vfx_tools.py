"""Read-only tools and local grading for the fictional VFX cases. Python 3.10+."""
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parent

def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def reachable(snapshot, effect):
    pending, seen = [effect], set()
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(snapshot["assets"].get(node, {}).get("refs", []))
    return seen

def audit(snapshot, platform):
    limit = read(ROOT / "inputs" / "policy.json")["limits_px"][platform]
    issues = set()
    for effect in snapshot["deliver"]:
        for node in reachable(snapshot, effect):
            asset = snapshot["assets"].get(node)
            if asset is None:
                issues.add("missing:" + node)
            elif max(asset.get("width", 0), asset.get("height", 0)) > limit:
                issues.add("oversize:" + node)
    return sorted(issues)

def delta(bundle, platform):
    old = audit(bundle["previous"], platform)
    return sorted(set(audit(bundle["current"], platform)).difference(old))

def impact(snapshot, texture):
    return sorted(fx for fx in snapshot["deliver"] if texture in reachable(snapshot, fx))

def grade(split, predictions):
    expected = {x["id"]: x for x in read(ROOT / "answers" / (split + ".json"))}
    given = {}
    if not isinstance(predictions, list):
        raise ValueError("Predictions must be an array")
    for row in predictions:
        key = row["id"]
        if key in given or key not in expected:
            raise ValueError("Duplicate or unknown task ID: " + str(key))
        if not isinstance(row.get("items"), list) or not all(isinstance(x, str) for x in row["items"]):
            raise ValueError("items must be a list of strings: " + key)
        given[key] = row
    failed = [k for k, v in given.items()
              if v.get("action") != expected[k]["action"] or sorted(v["items"]) != sorted(expected[k]["items"])]
    missing = sorted(set(expected) - set(given))
    return dict(correct=len(given)-len(failed), total=len(expected),
                attempted=len(given), failed=failed, missing=missing)

if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("dev", "holdout"):
        sys.exit("Usage: python vfx_tools.py dev|holdout predictions.json")
    print(json.dumps(grade(sys.argv[1], read(sys.argv[2])), indent=2))
