"""Local, deterministic example. Does not load task IDs, labels, or an LLM."""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cases"))
from vfx_tools import audit, delta, impact, read


def run():
    bundle = read(ROOT / "cases" / "inputs" / "dev" / "Ember.json")
    now = bundle["current"]
    return {
        "source": "synthetic_resource_snapshot",
        "bundle": "Ember",
        "mobile_blockers": audit(now, "mobile"),
        "mobile_new": delta(bundle, "mobile"),
        "core_texture_impact": impact(now, "T_Ember_Core"),
        "pc_blockers": audit(now, "pc"),
    }


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=True, indent=2))
