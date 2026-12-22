# OpenCode Plan-Execute Orchestrator Plugin (v2)

Single-session Planner <-> Executor model switching for OpenCode **2.5.1+**, matching AGY Orchestrator mode (`plan` <-> `build` without spawning leaf subagents). Uses the native OpenCode v2 plugin export (`{ id: "opencode.orchestrator", setup(ctx) }`) with zero external dependencies and Standard JSON Schema v1 tool schemas.

## Features

- **Read-only Planner (`plan`):** Blocks `edit`, `write`, `patch`, and `enter_plan_mode`. Hands off via `exit_plan_mode({ plan })`.
- **Executor (`build`):** Runs edits and tests, blocks `exit_plan_mode`, and hands back via `enter_plan_mode({ reason, summary })`.
- **Zero-extra-step deterministic handoffs:** Listens to `session.step.ended` and immediately calls `ctx.session.interrupt({ sessionID, resume: false })` after `exit_plan_mode` / `enter_plan_mode` (or a checkpoint) so OpenCode stops before wasting another LLM step against `max_steps` limits. User Escape interrupts remain undisturbed.
- **Scheduled review checkpoints:** Tracks completed Executor steps via `session.step.ended` and automatically interrupts + hands back to the Planner every `maxExecutorSteps` (default `15` in plugin, `25` in Nix/headless CLI; `0` disables).
- **Auto-review:** Subscribes to `session.execution.succeeded` and `session.execution.interrupted`; when the Executor turn ends without explicitly handing back, automatically switches back to the Planner agent+model (preserving `#variant`) for verification.
- **Compaction guard:** Hooks `session.hook("compaction")` to preserve the full end-to-end roadmap and prevent temporary per-milestone Executor guards from being promoted into global requirements during auto-compaction.
- **Dual handoff mode:**
  - `prompt_async` (interactive TUI): uses `ctx.session.switchAgent`, `ctx.session.switchModel`, and `ctx.session.prompt`.
  - `external` (headless `local-ai-orchestrate --mode plan-execute`): writes atomic JSON handoffs to `OPENCODE_ORCHESTRATOR_HANDOFF_FILE`.
- **Safe by default:** `defaultEnabled` is `false`, so ordinary OpenCode sessions are untouched. Automatically bypassed when `LOCAL_AI_ORCHESTRATOR_DEPTH >= 2`.

## Usage

In OpenCode:

```text
/orchestrate
/orchestrate on
/orchestrate off
/orchestrate swap
/orchestrate review on|off
/orchestrate checkpoint 15|off
/orchestrate primary/planner-model#medium gpu-box/coder-model#high --save
```

## Install-Time Customization

Defaults start hardware-agnostic (`planner: null`, `executor: null`) until seeded at install time or configured via `/orchestrate <planner> <executor> --save`.

### Portable installer (`scripts/install.sh`)

```bash
# Resolve directly from roles defined in ~/.config/local-ai-orchestrator/config.json:
./scripts/install.sh --planner-role planner --executor-role coder --max-executor-steps 25

# Or specify explicit OpenCode provider/model[#variant] specs:
./scripts/install.sh --planner primary/planner-model#medium --executor gpu-box/coder-model#high --force-orchestrator-config
```

### Home Manager module (`nix/home-manager-module.nix`)

```nix
programs.local-ai-orchestrator.opencodeOrchestrator = {
  enable = true;
  plannerRole = "planner";   # or set planner = "provider/model#effort"
  executorRole = "coder";    # or set executor = "provider/model#effort"
  maxExecutorSteps = 25;
  manageConfig = "seed";     # "seed" (default, keeps --save writable) | "force" | "none"
};
```

## Config & Env Overrides

Default config file: `~/.config/opencode/orchestrator.json` (overridable via `OPENCODE_ORCHESTRATOR_CONFIG`).

| Env var | Purpose |
| --- | --- |
| `OPENCODE_ORCHESTRATOR_AUTO=1` | Auto-enable for new sessions |
| `OPENCODE_ORCHESTRATOR_PLANNER` | Planner `provider/model[#variant]` |
| `OPENCODE_ORCHESTRATOR_EXECUTOR` | Executor `provider/model[#variant]` |
| `OPENCODE_ORCHESTRATOR_PLANNER_AGENT` | Agent for plan phase (default `plan`) |
| `OPENCODE_ORCHESTRATOR_EXECUTOR_AGENT` | Agent for execute phase (default `build`) |
| `OPENCODE_ORCHESTRATOR_AUTO_REVIEW` | `0`/`1` toggle |
| `OPENCODE_ORCHESTRATOR_MAX_HANDOFFS` | Circuit breaker cap (default `0` = unlimited) |
| `OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS` | Deterministic planner review checkpoint interval (default `15` in plugin, `25` in Nix/headless CLI; `0` disables) |
| `OPENCODE_ORCHESTRATOR_HANDOFF_MODE` | `prompt_async` or `external` |
| `OPENCODE_ORCHESTRATOR_HANDOFF_FILE` | Atomic handoff file path for `external` mode |
| `OPENCODE_ORCHESTRATOR_PHASE` | Phase override (`plan` or `execute`) |
| `OPENCODE_ORCHESTRATOR_STATE_FILE` | Session state persistence path |

## Tests

```bash
node --test orchestrator.test.mjs
```
