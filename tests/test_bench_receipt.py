import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bench_receipt import BenchError, compare, load_spec, main, run  # noqa: E402

EXAMPLE = ROOT / "examples" / "esp32-button"
SPEC = EXAMPLE / "boot-and-button.json"
quiet = lambda message: None  # noqa: E731


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.out)

    def test_good_log_passes_and_records_identity(self):
        receipt = run(SPEC, replay=EXAMPLE / "good.log", out=self.out, notify=quiet)
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(receipt["board"]["mac"], "24:6f:28:a1:b2:c3")
        self.assertEqual(receipt["facts"]["app_version"], "0.3.0")
        self.assertEqual(len(receipt["firmware"]["config"]["sha256"]), 64)
        saved = json.loads(Path(receipt["receipt"]).read_text())
        self.assertEqual(saved["id"], receipt["id"])
        self.assertIn("button: pressed gpio=0", (self.out / saved["log"]).read_text())

    def test_panic_stops_the_run_and_compare_lists_regressions(self):
        good = run(SPEC, replay=EXAMPLE / "good.log", out=self.out, notify=quiet)
        bad = run(SPEC, replay=EXAMPLE / "panic.log", out=self.out, notify=quiet)
        self.assertEqual(bad["failure"]["kind"], "forbidden")
        self.assertEqual([s["status"] for s in bad["steps"]][-2:], ["skipped", "skipped"])
        diff = compare(good["receipt"], bad["receipt"])
        self.assertEqual(diff["regressions"], ["led follows", "status reply"])
        started = next(item for item in diff["changes"]["steps"] if item["name"] == "app started")
        self.assertEqual(started["t"]["delta"], 0.527)

    def test_timeout_and_slow_steps_fail(self):
        log = self.out / "slow.log"
        log.write_text("[0.1] rst:0x1 (POWERON_RESET)\n[0.2] MAC: 24:6f:28:a1:b2:c3\n[9.0] app: ready v0.3.0\n")
        receipt = run(SPEC, replay=log, notify=quiet)
        self.assertEqual(receipt["failure"], {"kind": "too_slow", "step": 3})
        log.write_text("[0.1] rst:0x1 (POWERON_RESET)\n")
        receipt = run(SPEC, replay=log, notify=quiet)
        self.assertEqual(receipt["failure"]["kind"], "timeout")
        self.assertEqual(receipt["failure"]["step"], 2)

    def test_invalid_specs_and_exit_codes(self):
        bad = self.out / "bad.json"
        bad.write_text(json.dumps({"steps": [{"expect": "(", "send": "x"}]}))
        with self.assertRaises(BenchError):
            load_spec(bad)
        with open(os.devnull, "w") as sink:
            stdout, stderr, sys.stdout, sys.stderr = sys.stdout, sys.stderr, sink, sink
            try:
                self.assertEqual(main(["run", str(SPEC), "--replay", str(EXAMPLE / "good.log"), "--out", str(self.out)]), 0)
                self.assertEqual(main(["run", str(SPEC), "--replay", str(EXAMPLE / "panic.log"), "--out", str(self.out)]), 1)
                self.assertEqual(main(["run", str(bad)]), 2)
            finally:
                sys.stdout, sys.stderr = stdout, stderr


@unittest.skipUnless(hasattr(os, "openpty"), "needs a POSIX pseudo-terminal")
class LiveSerialTests(unittest.TestCase):
    def test_pty_device_answers_the_status_command(self):
        master, slave = os.openpty()
        import tty
        tty.setraw(slave)
        port = os.ttyname(slave)
        received = []

        def device():
            time.sleep(0.6)  # pyserial clears pending input when it opens the port
            for line in ["rst:0x1 (POWERON_RESET)", "MAC: 24:6f:28:a1:b2:c3", "app: ready v0.3.0"]:
                os.write(master, (line + "\r\n").encode())
                time.sleep(0.05)
            time.sleep(0.2)
            os.write(master, b"button: pressed gpio=0\r\nled: on\r\n")
            data = b""
            while b"\n" not in data:
                data += os.read(master, 64)
            received.append(data)
            os.write(master, b"status: state=idle presses=1\r\n")

        threading.Thread(target=device, daemon=True).start()
        receipt = run(SPEC, port=port, notify=quiet)
        os.close(master)
        os.close(slave)
        self.assertEqual(receipt["status"], "pass", receipt.get("failure"))
        self.assertEqual(received, [b"status\n"])
        self.assertEqual(receipt["facts"]["state"], "idle")


if __name__ == "__main__":
    unittest.main()
