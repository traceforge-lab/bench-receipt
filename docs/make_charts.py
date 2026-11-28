"""Rebuild the README figure from the recorded example logs: python docs/make_charts.py"""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "docs")]
from bench_receipt import run  # noqa: E402
import svgchart  # noqa: E402

EXAMPLE = ROOT / "examples/esp32-button"
SHORT = {"power-on reset": "reset", "chip identity": "MAC", "app started": "ready",
         "button event": "button", "led follows": "LED", "status reply": "status"}


def events(log):
    receipt = run(EXAMPLE / "boot-and-button.json", replay=EXAMPLE / log, notify=lambda m: None)
    out = [(s["t"], SHORT[s["name"]], "ok") for s in receipt["steps"]
           if s.get("action") == "expect" and s["status"] == "pass"]
    if receipt.get("failure", {}).get("kind") == "forbidden":
        out.append((receipt["failure"]["t"], "panic", "fail"))
    return receipt, out


good, good_events = events("good.log")
bad, bad_events = events("panic.log")
svgchart.timeline(
    ROOT / "docs/timeline.svg",
    "What the board did, second by second",
    "Recorded runs of two firmware builds. Both built fine; only the bench run shows the crash.",
    [(f"v{good['facts']['app_version']} ✓", "s1", good_events), (f"v{bad['facts']['app_version']} ✗", "s2", bad_events)],
    8,
    note="Each receipt stores the firmware commit, binary and config hashes, board MAC, and the full timestamped log.",
)
print("wrote docs/timeline.svg")
