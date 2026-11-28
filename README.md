<!-- traceforge:header:start -->
<p align="center"><img src=".github/assets/banner.svg" alt="BenchReceipt: Ties a bench test on real hardware to the firmware revision, board and configuration, with a timestamped serial log." width="100%"></p>

<p align="center">
  <a href="https://github.com/traceforge-lab/bench-receipt/actions/workflows/ci.yml"><img src="https://github.com/traceforge-lab/bench-receipt/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+">
  <a href="#install"><img src="https://img.shields.io/badge/Claude%20Code-plugin-D97757?logo=claude&logoColor=white" alt="Claude Code plugin"></a>
</p>

<p align="center"><a href="#how-it-works">How it works</a> · <a href="#install">Install</a> · <a href="#example">Example</a> · <a href="#spec">Spec</a> · <a href="#support">Support</a></p>
<!-- traceforge:header:end -->

A successful build says little about how the firmware behaves on a specific board. BenchReceipt runs a short bench test over the serial port, checks the board's output against the sequence you expect, and writes a receipt: the firmware commit and whether the tree was dirty, hashes of the binary and config, the board's identity (including the MAC read from its own boot log), every step with its timestamp, and the full timestamped serial log. Two receipts can be compared to see exactly what changed between revisions.

It works with any device that logs over a serial port. The example targets an ESP32 over USB.

## Results on the example

![Timeline of two recorded runs: v0.3.0 reaches reset, MAC, ready, button, LED, and status; v0.3.1 boots 0.5 s slower and panics right after the button press](docs/timeline.svg)

Both firmware builds boot and pass the build. Only the bench run shows that v0.3.1 boots half a second later and crashes as soon as the button is pressed. `bench-receipt compare` lists the same facts from the two receipts.

| Step | v0.3.0 | v0.3.1 |
| --- | --- | --- |
| app ready | 1.204 s | 1.731 s (+0.527 s) |
| button event | 6.850 s | 7.402 s |
| LED follows | pass | fail: Guru Meditation Error |
| status reply | pass | skipped |

## How it works

```mermaid
flowchart LR
    S[Spec: expect, send,<br/>operator, forbid] --> R[Reset the board<br/>RTS pulse]
    R --> Rd[Read serial lines<br/>with timestamps]
    Rd --> M{Next step matches?<br/>forbidden text?}
    M -- match --> N[record t + captures<br/>e.g. MAC, version]
    N --> Rd
    M -- panic or timeout --> F[fail, skip the rest]
    G[git commit, dirty flag<br/>binary + config hashes] --> Rc
    N & F --> Rc[(Receipt .json + .log<br/>id = hash of receipt)]
    Rc --> C[compare old new:<br/>regressions, timing, captures]
```

## Install

Use Python 3.10 or newer.

```sh
git clone https://github.com/traceforge-lab/bench-receipt.git
cd bench-receipt
python -m pip install .
```

In Claude Code:

```text
/plugin marketplace add traceforge-lab/bench-receipt
/plugin install bench-receipt@traceforge-bench-receipt
/reload-plugins
```

## Example

`examples/esp32-button` checks the boot, a press of the BOOT button, the LED response, and a `status` console command. Flash your firmware, then:

```sh
bench-receipt run examples/esp32-button/boot-and-button.json --port /dev/ttyUSB0
```

Without hardware, replay the recorded logs:

```sh
cd examples/esp32-button
bench-receipt run boot-and-button.json --replay good.log    # pass
bench-receipt run boot-and-button.json --replay panic.log   # fail: Guru Meditation Error after the button press
bench-receipt compare receipts/<good>.json receipts/<panic>.json
```

```text
regressions: led follows, status reply
app started: 1.204 s → 1.731 s (+0.527), app_version 0.3.0 → 0.3.1
```

## Spec

```json
{
  "name": "boot-and-button",
  "board": {"id": "bench-esp32-a", "model": "ESP32-DevKitC V4"},
  "serial": {"baud": 115200, "reset": "rts"},
  "firmware": {"repo": ".", "binary": "build/app.bin", "config": "sdkconfig"},
  "forbid": ["Guru Meditation Error", "Brownout detector"],
  "steps": [
    {"name": "power-on reset", "expect": "rst:0x1 \\(POWERON_RESET\\)", "timeout": 5},
    {"name": "chip identity", "expect": "MAC: (?P<mac>[0-9a-f:]{17})"},
    {"name": "press button", "operator": "Press the BOOT button once."},
    {"name": "button event", "expect": "button: pressed", "timeout": 30},
    {"name": "led follows", "expect": "led: on", "within": 0.5},
    {"name": "status command", "send": "status\n"},
    {"name": "status reply", "expect": "status: state=(?P<state>\\w+)"}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `board` | Free-form identity. Named captures `mac`, `chip`, `chip_id`, `serial`, or `revision` are added to it. |
| `serial` | `port` (or `--port`, or `BENCH_RECEIPT_PORT`), `baud`, and `reset`: `rts` pulses RTS (EN on ESP32 dev boards) before listening, `none` listens as is. Any pyserial URL works, such as `rfc2217://host:port`. |
| `firmware` | `repo` (git checkout; `--firmware` overrides), `binary` and `config` paths inside it to hash, and an optional `version`. |
| `forbid` | Patterns that fail the run as soon as they appear on any line. |
| `timeout` | Default seconds an `expect` step waits (10). |
| `settle` | Seconds to keep listening after the last step, so late crashes are caught. |
| steps | `expect` (regex; `timeout`, `within` for a latency limit from the start of the step, named groups become `facts`), `send` (text written to the port), `operator` (instruction printed to stderr; the run continues), `wait` (seconds of listening). |

Each run writes `<time>-<test>-<id>.json` and `.log` to `--out` (default `receipts/`). The ID is a hash of the receipt, and the receipt also stores hashes of the spec and of the log. Set `BENCH_RECEIPT_OPERATOR` to record who ran the test.

`run` returns 0 when every step passes, 1 when a step fails, and 2 when the spec, port, or firmware files cannot be used. `compare` returns 1 when a step that passed in the old receipt does not pass in the new one.

BenchReceipt does not flash firmware. Flash with your usual tool (`idf.py flash`, `pio run -t upload`, `esptool.py`) and then run the test, so the receipt records what was actually on the board.

## Contribute

`python docs/make_charts.py` reruns the example and rebuilds the figure in `docs/`. Run `python -m unittest discover -s tests -v`. On Linux and macOS the tests include a live run against a simulated device on a pseudo-terminal. Use `claude plugin validate .` to check the marketplace metadata.

<!-- traceforge:footer:start -->

## Project layout

| Path | Contents |
| --- | --- |
| [`.claude-plugin/`](.claude-plugin) | Claude Code marketplace manifest |
| [`.github/`](.github) | CI workflows, issue and pull request templates |
| [`docs/`](docs) | Guides, README figures and the script that rebuilds them |
| [`examples/`](examples) | Runnable examples and fixtures used in this README |
| [`plugins/bench-receipt/`](plugins/bench-receipt) | Claude Code plugin: manifest, skills, and its README |
| [`src/`](src) | Library and command-line source |
| [`tests/`](tests) | Test suite |
| [`pyproject.toml`](pyproject.toml) | Python package metadata |

## Support

Questions, bugs and ideas are welcome in English or Portuguese.

- 🐞 [Report a bug or request a feature](https://github.com/traceforge-lab/bench-receipt/issues/new/choose)
- 🤝 [Contributing guide](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md)
- 🔒 [Security policy](SECURITY.md). Report vulnerabilities privately; never in a public issue.

## More from TraceForge Lab

| Project | What it does |
| --- | --- |
| [**FitLoop**](https://github.com/traceforge-lab/fit-loop) | Closes the loop between a printed fit test and the editable clearance parameter in your Fusion 360 model. |
| [**ProofGate**](https://github.com/traceforge-lab/proof-gate) | Stops Claude Code from claiming tests pass or a bug is fixed unless a check ran after the last edit and succeeded. |
| [**VerifyStamp**](https://github.com/traceforge-lab/verify-stamp) | Shows which verification results still apply to the code in your Git worktree, and marks the rest stale. |
| [**SourceLedger**](https://github.com/traceforge-lab/source-ledger) | Keeps each claim tied to its source file, page and excerpt, and lists the claims to review when a source changes. |
| [**ThreadRelay**](https://github.com/traceforge-lab/threadrelay) | Recover past project decisions in Claude Code from the conversations you choose, with sources. Local-only. |

→ [All TraceForge Lab projects](https://github.com/traceforge-lab)

## License

Released under the [MIT](LICENSE) license.

---

<p align="center"><sub>Maintained by <a href="https://github.com/traceforge-lab">TraceForge Lab</a> · BenchReceipt</sub></p>
<!-- traceforge:footer:end -->
