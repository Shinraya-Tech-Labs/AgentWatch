# CLI Commands

AgentWatch groups its commands into a small number of Typer sub-applications.
Run `panoptis --help` to see the top level, or `panoptis <group> --help` for
any group.

> **Note on naming.** The environment check is `panoptis check-env` (the
> function behind it is `verify_environment`). There is no `panoptis cli ...`
> group — `animator.py` in particular is an internal presentation helper, not a
> command.

For the unified `panopti` terminal command center (`demo`, `doctor`, `top`/`live`, `bench`, `witness verify`, `attest`, `replay`, and `synth`), see [Panopti CLI Commands](panopti.md).

## Top-level commands

| Command | Description |
|---|---|
| `panoptis check-env` | Structural install + dependency + environment check. |
| `panoptis doctor` | Broader diagnostic of the local setup. |

```bash
panoptis check-env