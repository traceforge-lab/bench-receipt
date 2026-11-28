"""Run a bench test over a serial port and write a receipt tied to the firmware revision."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time

LOG_LINE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\]\s?(.*)$")


class BenchError(Exception):
    """The spec, the port, or the firmware metadata could not be used."""


def load_spec(path):
    try:
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BenchError(f"{path}: {error}") from error
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise BenchError(f"{path}: 'steps' must be a nonempty list")
    for number, step in enumerate(steps, 1):
        kinds = [key for key in ("expect", "send", "operator", "wait") if key in step]
        if len(kinds) != 1:
            raise BenchError(f"{path}: step {number} needs exactly one of expect, send, operator, wait")
        if "expect" in step:
            try:
                re.compile(step["expect"])
            except re.error as error:
                raise BenchError(f"{path}: step {number} pattern: {error}") from error
    for pattern in spec.get("forbid", []):
        try:
            re.compile(pattern)
        except re.error as error:
            raise BenchError(f"{path}: forbid pattern {pattern!r}: {error}") from error
    return spec


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def firmware_info(spec, base, override=None):
    settings = dict(spec.get("firmware", {}))
    if override:
        settings["repo"] = override
    info = {}
    repo = (base / settings.get("repo", ".")).resolve()
    commit = git(repo, "rev-parse", "HEAD")
    if commit:
        info["commit"] = commit
        info["describe"] = git(repo, "describe", "--always", "--dirty", "--tags")
        info["dirty"] = bool(git(repo, "status", "--porcelain", "--untracked-files=no"))
    for field in ("binary", "config"):
        if field in settings:
            path = (repo / settings[field]) if commit else (base / settings[field])
            if not path.exists():
                raise BenchError(f"firmware {field} {path} does not exist; build first or fix the spec")
            info[field] = {"path": settings[field], "sha256": file_sha256(path)}
    if "version" in settings:
        info["version"] = settings["version"]
    return info


class SerialSource:
    """Read lines from a serial port with pyserial (any URL pyserial accepts)."""

    def __init__(self, port, baud, reset):
        try:
            import serial
        except ImportError as error:
            raise BenchError("pyserial is required: python -m pip install pyserial") from error
        try:
            self.port = serial.serial_for_url(port, baudrate=baud, timeout=0.05)
        except (serial.SerialException, ValueError, OSError) as error:
            raise BenchError(f"cannot open {port}: {error}") from error
        self.buffer = b""
        self.start = time.monotonic()
        if reset == "rts":
            # ESP32 dev boards wire RTS to EN: pulse it to reboot into the application.
            try:
                self.port.dtr = False
                self.port.rts = True
                time.sleep(0.1)
                self.port.rts = False
            except (OSError, ValueError):
                pass
            self.start = time.monotonic()

    def lines(self):
        data = self.port.read(4096)
        self.buffer += data
        found = []
        while b"\n" in self.buffer:
            raw, self.buffer = self.buffer.split(b"\n", 1)
            found.append((round(time.monotonic() - self.start, 3), raw.decode("utf-8", "replace").rstrip("\r")))
        return found

    def send(self, text):
        self.port.write(text.encode("utf-8"))
        self.port.flush()

    def elapsed(self):
        return time.monotonic() - self.start

    def close(self):
        self.port.close()


class ReplaySource:
    """Feed a recorded log (`[  1.234] text` per line) through the same checks."""

    def __init__(self, path):
        self.entries = []
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            match = LOG_LINE.match(line)
            if match:
                self.entries.append((float(match[1]), match[2]))
        self.index = 0
        self.clock = 0.0

    def lines(self):
        if self.index < len(self.entries):
            entry = self.entries[self.index]
            self.index += 1
            self.clock = max(self.clock, entry[0])
            return [entry]
        self.clock += 0.05
        return []

    def send(self, text):
        pass

    def elapsed(self):
        return self.clock

    def close(self):
        pass


def run(spec_path, port=None, baud=None, replay=None, firmware=None, out=None, notify=None):
    spec_path = Path(spec_path).resolve()
    spec = load_spec(spec_path)
    base = spec_path.parent
    serial_settings = spec.get("serial", {})
    fw = firmware_info(spec, base, firmware)
    if replay:
        source = ReplaySource(replay)
    else:
        port = port or serial_settings.get("port") or os.environ.get("BENCH_RECEIPT_PORT")
        if not port:
            raise BenchError("no serial port: pass --port, set serial.port, or set BENCH_RECEIPT_PORT")
        source = SerialSource(port, baud or serial_settings.get("baud", 115200), serial_settings.get("reset", "none"))
    notify = notify or (lambda message: print(message, file=sys.stderr, flush=True))
    started = datetime.now(timezone.utc)
    forbid = [re.compile(pattern) for pattern in spec.get("forbid", [])]
    log = []
    pending = []
    results = []
    facts = {}
    failure = None

    def pump():
        nonlocal failure
        for stamp, text in source.lines():
            log.append((stamp, text))
            pending.append((stamp, text))
            for pattern in forbid:
                if pattern.search(text) and failure is None:
                    failure = {"kind": "forbidden", "pattern": pattern.pattern, "line": text, "t": stamp}

    try:
        for number, step in enumerate(spec["steps"], 1):
            name = step.get("name", f"step {number}")
            entry = {"step": number, "name": name}
            if failure:
                results.append({**entry, "status": "skipped"})
                continue
            if "send" in step:
                source.send(step["send"])
                entry.update(action="send", text=step["send"], status="done", t=round(source.elapsed(), 3))
            elif "operator" in step:
                notify(f"[bench-receipt] {step['operator']}")
                entry.update(action="operator", text=step["operator"], status="done", t=round(source.elapsed(), 3))
            elif "wait" in step:
                deadline = source.elapsed() + float(step["wait"])
                while source.elapsed() < deadline and not failure:
                    pump()
                    if not replay:
                        time.sleep(0.01)
                entry.update(action="wait", seconds=step["wait"], status="done")
            else:
                pattern = re.compile(step["expect"])
                timeout = float(step.get("timeout", spec.get("timeout", 10)))
                began = source.elapsed()
                matched = None
                while matched is None and not failure:
                    while pending and matched is None:
                        stamp, text = pending.pop(0)
                        hit = pattern.search(text)
                        if hit:
                            matched = (stamp, text, hit)
                    if matched or source.elapsed() - began > timeout:
                        break
                    pump()
                    if replay and source.index >= len(source.entries) and not pending:
                        break
                    if not replay:
                        time.sleep(0.005)
                entry.update(action="expect", pattern=step["expect"], timeout=timeout)
                if matched:
                    stamp, text, hit = matched
                    entry.update(status="pass", t=stamp, line=text)
                    if hit.groupdict():
                        entry["captures"] = hit.groupdict()
                        facts.update({key: value for key, value in hit.groupdict().items() if value is not None})
                    if "within" in step and stamp - began > float(step["within"]):
                        entry.update(status="fail", problem=f"matched after {stamp - began:.3f}s, limit {step['within']}s")
                        failure = failure or {"kind": "too_slow", "step": number}
                elif failure:
                    entry["status"] = "fail"
                    entry["problem"] = f"forbidden output: {failure['line']}"
                else:
                    entry.update(status="fail", problem=f"no line matched within {timeout}s")
                    failure = {"kind": "timeout", "step": number, "pattern": step["expect"]}
            results.append(entry)
        if not failure and spec.get("settle"):
            deadline = source.elapsed() + float(spec["settle"])
            while source.elapsed() < deadline and not failure:
                pump()
                if not replay:
                    time.sleep(0.01)
    finally:
        source.close()
    ended = datetime.now(timezone.utc)

    board = dict(spec.get("board", {}))
    for key, value in facts.items():
        if key in ("mac", "chip", "chip_id", "serial", "revision"):
            board.setdefault(key, value)
    receipt = {
        "test": spec.get("name", spec_path.stem),
        "status": "fail" if failure or any(item["status"] == "fail" for item in results) else "pass",
        "board": board,
        "firmware": fw,
        "facts": facts,
        "bench": {"host": platform.node(), "port": "replay" if replay else port,
                  "baud": None if replay else (baud or serial_settings.get("baud", 115200)),
                  "operator": os.environ.get("BENCH_RECEIPT_OPERATOR")},
        "started": started.isoformat(timespec="seconds"),
        "ended": ended.isoformat(timespec="seconds"),
        "spec": {"path": str(spec_path.relative_to(Path.cwd()) if spec_path.is_relative_to(Path.cwd()) else spec_path),
                 "sha256": file_sha256(spec_path)},
        "steps": results,
    }
    if failure:
        receipt["failure"] = failure
    log_text = "".join(f"[{stamp:9.3f}] {text}\n" for stamp, text in log)
    receipt["log_sha256"] = hashlib.sha256(log_text.encode("utf-8")).hexdigest()
    receipt["id"] = hashlib.sha256(json.dumps(receipt, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    if out:
        folder = Path(out)
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{started.strftime('%Y%m%dT%H%M%SZ')}-{receipt['test']}-{receipt['id']}"
        stem = re.sub(r"[^\w.-]+", "_", stem)
        (folder / f"{stem}.log").write_text(log_text, encoding="utf-8")
        receipt["log"] = f"{stem}.log"
        (folder / f"{stem}.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        receipt["receipt"] = str(folder / f"{stem}.json")
    return receipt


def compare(old_path, new_path):
    try:
        old = json.loads(Path(old_path).read_text(encoding="utf-8"))
        new = json.loads(Path(new_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BenchError(str(error)) from error
    changes = {"firmware": {}, "board": {}, "steps": [], "status": [old.get("status"), new.get("status")]}
    for section in ("firmware", "board"):
        for key in sorted(set(old.get(section, {})) | set(new.get(section, {}))):
            before, after = old.get(section, {}).get(key), new.get(section, {}).get(key)
            if before != after:
                changes[section][key] = {"before": before, "after": after}
    old_steps = {step["name"]: step for step in old.get("steps", [])}
    regressions = []
    for step in new.get("steps", []):
        previous = old_steps.get(step["name"])
        if not previous:
            changes["steps"].append({"name": step["name"], "change": "new step", "status": step["status"]})
            continue
        item = {"name": step["name"]}
        if previous["status"] != step["status"]:
            item["status"] = [previous["status"], step["status"]]
            if previous["status"] == "pass" and step["status"] != "pass":
                regressions.append(step["name"])
        timed = previous.get("action") == "expect" and step.get("action") == "expect"
        if timed and isinstance(previous.get("t"), (int, float)) and isinstance(step.get("t"), (int, float)):
            delta = round(step["t"] - previous["t"], 3)
            if abs(delta) >= 0.05:
                item["t"] = {"before": previous["t"], "after": step["t"], "delta": delta}
        if previous.get("captures") != step.get("captures"):
            item["captures"] = {"before": previous.get("captures"), "after": step.get("captures")}
        if len(item) > 1:
            changes["steps"].append(item)
    return {"old": old.get("id"), "new": new.get("id"), "regressions": regressions, "changes": changes}


def utf8_stdout():
    """JSON output keeps non-ASCII text; make sure a Windows console can print it."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower() != "utf-8":
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def main(argv=None):
    utf8_stdout()
    parser = argparse.ArgumentParser(prog="bench-receipt", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="run a bench test and write a receipt")
    run_parser.add_argument("spec")
    run_parser.add_argument("--port", help="serial port or pyserial URL (or BENCH_RECEIPT_PORT)")
    run_parser.add_argument("--baud", type=int)
    run_parser.add_argument("--replay", help="check a recorded .log instead of a live port")
    run_parser.add_argument("--firmware", help="firmware git checkout (overrides firmware.repo)")
    run_parser.add_argument("--out", default="receipts", help="folder for receipts and logs (receipts)")
    compare_parser = commands.add_parser("compare", help="compare two receipts")
    compare_parser.add_argument("old")
    compare_parser.add_argument("new")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            receipt = run(args.spec, args.port, args.baud, args.replay, args.firmware, args.out)
            print(json.dumps(receipt, indent=2, ensure_ascii=False))
            return 0 if receipt["status"] == "pass" else 1
        result = compare(args.old, args.new)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1 if result["regressions"] else 0
    except BenchError as error:
        print(json.dumps({"status": "error", "error": str(error)}, indent=2))
        return 2


if __name__ == "__main__":
    sys.exit(main())
