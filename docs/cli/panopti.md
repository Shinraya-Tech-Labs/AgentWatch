# Panopti CLI Commands

The `panopti` command is the unified terminal command center for Panopti and
PANOPTIS. Run `panopti` with no arguments to see the built-in summary, or see
[CLI Commands](commands.md) for the core `panoptis` subcommands.

Any command not listed below is delegated directly to `panoptis`.

---

## `demo`

Runs a **scripted terminal illustration** of Panopti.

> **Note:** `panopti demo` is a scripted illustration and **not the real
> pipeline**.

**Flags**
* `--fast`: Run the illustration at a faster pace.
* `--no-color`: Disable colored terminal output.
* `--theme <name>`: Select a visual theme for the demo.
* `--kill-file <path>`: Stop the demo if the specified file appears.

**Example**
```bash
panopti demo --fast --no-color
```

**Exit codes**
* Returns the exit code from `run_interactive_demo(...)` (typically `0` on normal completion).

---

## `doctor`

Runs system, interceptor, and circuit breaker health checks and prints the
`PANOPTI RUNTIME DOCTOR` diagnostic report along with the overall status.

**Flags**
* None documented in `panopti/cli.py`.

**Example**
```bash
panopti doctor
```

**Exit codes**
* `0`: Diagnostic report printed.

---

## `top` / `live`

Starts the interactive terminal live monitor (`PANOPTI LIVE MONITOR`) using a
selected profile and circuit breaker thresholds. `top` and `live` are aliases
for the same command.

**Flags**
* `--profile <name>`: Profile to load (default: `devops`). Available profiles: `fintech`, `devops`, `healthcare`, `support`.
* `--cooldown <s>`: Circuit breaker cooldown in seconds (default: `60`, minimum: `0`).
* `--max-failures <n>`: Maximum consecutive failures before tripping the breaker (default: `3`, minimum: `1`).

**Example**
```bash
panopti live --profile devops --cooldown 60 --max-failures 3
```

**Exit codes**
* `0`: Monitor started and exited cleanly.
* `2`: Invalid `--cooldown` or `--max-failures` value (missing value, non-integer, or below minimum).

---

## `bench`

Measures interception latency overhead over a configurable number of
iterations.

**Flags**
* `--iterations <n>`: Number of iterations to run (default: `10000`, minimum: `1`).
* `-h`, `--help`: Print usage and exit.

**Example**
```bash
panopti bench --iterations 10000
```

**Exit codes**
* `0`: Benchmark completed, or help printed with `-h`/`--help`.
* `2`: Invalid `--iterations` value or unexpected argument.

---

## `witness verify` (alias: `court verify`)

Verifies a cryptographic execution witness proof saved as JSON. The old
command name `court` is still supported as an alias for `witness` so existing
scripts continue to work.

**Syntax**
```bash
panopti witness verify <proof_file.json>
panopti court verify <proof_file.json>
```

**Sample input JSON** (from `WitnessChain.export_proof()`):
```json
{
  "root_hash": "<merkle-root-hash>",
  "entries": [
    {
      "agent": "agent",
      "action": "action_1",
      "details": { "key": "val" }
    }
  ]
}
```

**Example**
```bash
panopti witness verify test_proof.json
```

**Exit codes**
* `0`: Witness proof is cryptographically intact (`VERIFIED`).
* `1`: Tamper detected, file/JSON read error, or missing/invalid arguments.

---

## `attest verify`

Verifies an immutable cryptographic policy attestation seal (`.json`). There
is **no default key** — you must either pass `--key` or configure
`AGENTWATCH_ATTEST_KEYS` in your environment.

**Flags**
* `-k`, `--key <secret_key>`: Explicit signing key used to verify the seal.

**Sample input JSON** (produced by `AttestationEngine.create_seal(...).to_json()`):
```json
{
  "seal_id": "<seal-id>",
  "merkle_root": "abc123merkle",
  "tool_count": 3,
  "confidence_floor": 0.95,
  "policy_verdict": "<verdict>",
  "loop_status": "<status>",
  "signature": "<hmac-signature>"
}
```

**Example**
```bash
panopti attest verify seal.json --key "<secret_key>"
```

**Exit codes**
* `0`: Attestation seal is valid (`VERIFIED ATTESTATION SEAL`).
* `1`: Signature mismatch / corrupted seal, file read error, or missing/invalid arguments.
* `2`: No `--key` was supplied and no signing keyring is configured via `AGENTWATCH_ATTEST_KEYS`.

---

## `attest report`

Exports an attestation seal JSON file as a Markdown or HTML report.

**Flags**
* `-f`, `--format <md|html>`: Output format (default: `md`).
* `-o`, `--output <path>`: Write the report to a file instead of stdout.

**Example**
```bash
panopti attest report seal.json --format md --output report.md
```

**Exit codes**
* `0`: Report generated (written to stdout or `--output`).
* `1`: Missing/unexpected argument, unknown format, or error reading the seal / writing the report.

---

## `replay`

Runs a deterministic shadow replay of a recorded execution tape (`.json`) and
reports whether every recorded step matches without divergence.

**Syntax**
```bash
panopti replay <tape_file.json>
```

**Sample input JSON** (produced by `ReplayTape.to_json()`):
```json
{
  "calls": [
    {
      "step_index": 0,
      "tool_name": "step_a",
      "arguments": { "x": 1 },
      "result": "ok"
    }
  ]
}
```

**Example**
```bash
panopti replay tape.json
```

**Exit codes**
* `0`: All recorded steps matched deterministically (`REPLAY CONGRUENT`).
* `1`: Divergence detected, file/JSON read error, or missing tape path.

---

## `synth`

Analyzes a trace JSON file and synthesizes invariant contract
recommendations (for example, detecting `REPETITIVE_HAMMERING`).

**Syntax**
```bash
panopti synth <trace_file.json>
```

**Sample input JSON** (either a JSON array of events, or an object with an `"events"` key):
```json
[
  { "tool_name": "fetch" },
  { "tool_name": "fetch" },
  { "tool_name": "fetch" }
]
```

**Example**
```bash
panopti synth trace.json
```

**Exit codes**
* `0`: Synthesis completed and recommendations printed.
* `1`: Error reading/analyzing the trace file, or missing trace path.