# Local AI Orchestrator

A hardware-agnostic MCP server, CLI toolkit, and [Antigravity (`agy`)](https://antigravity.google) plugin for delegating bounded reconnaissance, log triage, and parallel code edits to local or LAN OpenAI-compatible AI workers across **OpenCode**, **Pi**, and the **Antigravity Python SDK**.

## Features

- **Zero hardcoded IPs, GPUs, or models**: Define any number of local/LAN endpoints and worker roles in a single `~/.config/local-ai-orchestrator/config.json` (or declaratively via Home Manager on NixOS).
- **Works with any OpenAI-compatible server**: Supports both `llama-swap` (live `/running` inspection + `/upstream/{model}/health` pre-warming) and plain OpenAI-compatible APIs (Ollama, vLLM, LM Studio, `llama.cpp`).
- **Model-homogeneous anti-thrashing waves**: Mark unified-memory or single-GPU hosts with `"mutually_exclusive_models": true` so the coordinator groups read-only scouting and parallel edit waves without thrashing multi-GB model weights.
- **Optional Wake-on-LAN per endpoint**: Built-in UpSnap PocketBase API support (secrets stay in a mode-`0600` `.env` file outside git) plus arbitrary custom wake commands (`etherwake`, `wakeonlan`, `ipmitool`, Home Assistant, etc.).
- **Three interchangeable sub-agent backends**:
  - `opencode` (default): Runs generic `local-scout` / `local-worker` agents with dynamic `OPENCODE_CONFIG_CONTENT` provider and `small_model` injection.
  - `pi`: Runs ephemeral `pi -p --no-session` with read-only tool locking for scout roles.
  - `sdk`: Runs `google.antigravity.LocalOpenAIAgentConfig` in-process with thread-safe `cwd`-bound tools.
- **Zero Python dependencies**: Core MCP server, wake helper, and CLI runner use only Python 3.10+ stdlib.

## MCP Tools Exposed (`local-ai-workers`)

| Tool | Purpose |
| :--- | :--- |
| `local_ai_status()` | Inspect configured endpoints, live loaded/available models, mutual-exclusivity flags, wake capabilities, roles, and available backends. |
| `run_worker(role, prompt, cwd?, backend?, reasoning_effort?, wake?, timeout_seconds?)` | Run a single scoped worker or read-only scout for any configured role, with automatic wake + pre-warming. |
| `run_parallel_workers(role, tasks, backend?, max_concurrency?, wake?, timeout_seconds?)` | Wake (if configured) and pre-warm a role's model once, then execute a homogeneous parallel batch of disjoint tasks. |
| `wake_endpoint(endpoint, action?)` | Check status (`"status"`) or wake (`"ensure"`) any configured endpoint with a wake hook. |

## Quick Start (Linux / macOS — Non-NixOS)

Prerequisites: Python 3.10+ and at least one execution backend (`opencode`, `pi`, or the optional `google-antigravity` Python SDK via `local-ai-sdk-install`).

Install from a versioned archive on [GitHub Releases](https://github.com/jbmay/local-ai-orchestrator/releases) (`local-ai-orchestrator-<tag>.tar.gz` or `.zip`), or clone the repository directly:

```bash
git clone https://github.com/jbmay/local-ai-orchestrator.git
cd local-ai-orchestrator
./scripts/install.sh
```

Then edit `~/.config/local-ai-orchestrator/config.json` with your endpoint URLs and model IDs (see [examples/config.single-host.json](examples/config.single-host.json) and [examples/config.dual-host-wol.json](examples/config.dual-host-wol.json)), and verify:

```bash
local-ai-worker --status
agy mcp list
agy plugin list
```

## Quick Start (NixOS / Home Manager Flake)

Add `local-ai-orchestrator` to your flake inputs:

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    local-ai-orchestrator = {
      url = "github:jbmay/local-ai-orchestrator";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };
}
```

Import `inputs.local-ai-orchestrator.homeManagerModules.default` in your Home Manager config and declare your endpoints and roles:

```nix
{ inputs, pkgs, ... }:
{
  imports = [ inputs.local-ai-orchestrator.homeManagerModules.default ];

  programs.local-ai-orchestrator = {
    enable = true;
    defaultBackend = "opencode";
    extraRuntimePackages = [
      inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.opencode
      inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.pi
      pkgs.uv
    ];

    endpoints = {
      primary = {
        url = "http://127.0.0.1:8080";
        api = "llama-swap";
        mutually_exclusive_models = true;
        description = "Primary local workstation";
      };
      gpu-node = {
        url = "http://192.0.2.50:8080";
        api = "llama-swap";
        description = "Secondary LAN GPU worker";
        wake = {
          type = "upsnap";
          env_file = "~/.config/local-ai-orchestrator/upsnap.env";
          device_ip = "192.0.2.50";
        };
      };
    };

    roles = {
      scout = {
        endpoint = "primary";
        model = "local-scout-model";
        mode = "read-only";
        max_concurrency = 2;
        context_window = 98304;
        max_tokens = 32768;
        description = "Read-only diagnostic and codebase scout";
      };
      parallel-worker = {
        endpoint = "primary";
        model = "local-parallel-model";
        mode = "edit";
        max_concurrency = 6;
        context_window = 65536;
        max_tokens = 32768;
        description = "Parallel disjoint edit/test worker";
      };
      fast-worker = {
        endpoint = "gpu-node";
        model = "gpu-worker-model";
        mode = "edit";
        max_concurrency = 1;
        context_window = 32768;
        max_tokens = 16384;
        description = "Fast single-stream edit/test worker";
      };
    };
  };
}
```

The Home Manager module automatically generates `~/.config/local-ai-orchestrator/config.json`, installs the wrapped CLI/MCP binaries, installs the generic OpenCode agents and provider config, merges Pi providers into `~/.pi/agent/models.json`, and installs/registers the `agy` plugin and MCP server.

## Wake-on-LAN Setup (Optional)

Keep UpSnap credentials outside git/Nix in a mode-`0600` env file:

```bash
local-ai-wake init-env
# Edit ~/.config/local-ai-orchestrator/upsnap.env with UPSNAP_URL + credentials
local-ai-wake list-devices gpu-node
local-ai-wake status gpu-node
```

For non-UpSnap wake methods (e.g. `wakeonlan`, `etherwake`, `ipmitool`), set `"wake": {"type": "command", "command": ["wakeonlan", "AA:BB:CC:DD:EE:FF"]}` on the endpoint.

## CLI & Local-First Escalation (`agy-delegate`)

Run workers directly or start in **Pi / OpenCode** using local models first and escalate frontier planning or review to Gemini via `agy-delegate` (or `/agy` inside Pi/OpenCode):

```bash
# Inspect live endpoints, models, and configured roles
local-ai-worker --status
local-ai-worker --list-roles

# Run any configured role from a terminal, Pi, or OpenCode
local-ai-worker scout --dir . "Summarize open TODOs in src/"
local-ai-worker fast-worker --dir ./app --effort medium "Add unit tests for parser.go"

# Escalate from Pi or OpenCode back up to Gemini via the authenticated agy CLI
agy-delegate --model gemini-4-neon-high -- 'Review src/auth.ts for session expiry bugs.'
```

On NixOS, set `programs.local-ai-orchestrator.agyPackage = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.antigravity-cli;` if you want `agy` bundled onto `agy-delegate`'s `PATH` automatically.

## Live Monitoring Dashboard (`local-ai-dashboard`)

Monitor active and recent subagents (`agy` MCP runs and `local-ai-worker` CLI runs), parallel waves, `llama-swap` loaded models, and real-time streaming transcripts (`text`, collapsible `thinking`, `tool_call`/`tool_result`, `stderr`, and rolling token/turn metrics).

### Local Mode (Single Workstation)

```bash
# Binds http://127.0.0.1:8420 with no auth; reads local sessions.db and probes endpoints
local-ai-dashboard
```

In local mode, the UI supports **Cancel** on running/orphaned workers and **Wake** on wake-configured endpoints.

### Hub Mode (Multi-Workstation / LAN / Homelab)

Run one central hub (read-only UI) and configure workstations to push batched lifecycle events, heartbeats, endpoint snapshots, and live transcript events asynchronously (fail-open if the hub is unreachable):

```bash
# On the hub (requires an ingest bearer token unless --allow-unauthenticated-ingest is set):
export LOCAL_AI_DASHBOARD_TOKEN="replace-with-strong-token"
local-ai-dashboard --mode hub --host 0.0.0.0 --port 8420 --db /data/hub.db
```

Or via Docker / Kubernetes using the included [Dockerfile](Dockerfile):

```bash
docker build -t local-ai-dashboard .
docker run -d --name local-ai-dashboard \
  -p 8420:8420 \
  -v local-ai-hub-data:/data \
  -e LOCAL_AI_DASHBOARD_TOKEN="replace-with-strong-token" \
  local-ai-dashboard
```

On each workstation, add a `"dashboard"` block in `~/.config/local-ai-orchestrator/config.json` (or `LOCAL_AI_DASHBOARD_PUSH_URL` + `LOCAL_AI_DASHBOARD_TOKEN` / `LOCAL_AI_DASHBOARD_TOKEN_FILE`):

```json
"dashboard": {
  "host_id": "workstation-a",
  "push_url": "http://192.0.2.10:8420",
  "token_file": "~/.config/local-ai-orchestrator/dashboard.env",
  "metadata_only": false
}
```

Set `"metadata_only": true` on sensitive workstations to push only status, timing, and token/turn metrics while keeping prompts and transcripts strictly local.

In Home Manager, you can also enable the local dashboard user service and push settings under `programs.local-ai-orchestrator.dashboard`:

```nix
programs.local-ai-orchestrator.dashboard = {
  hostId = "workstation-a";
  pushUrl = "http://192.0.2.10:8420";
  tokenFile = "~/.config/local-ai-orchestrator/dashboard.env";
  localService.enable = true;
};
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Local Development (`maru`)

This repository includes a [Maru Runner](https://github.com/defenseunicorns/maru-runner) task file ([tasks.yaml](tasks.yaml)) for running checks, packaging release archives, and installing locally:

```bash
# List all available tasks
maru run --list

# Run lint, unit tests, and plugin/manifest validations
maru run check

# Package portable full and standalone agy plugin archives into ./dist
maru run build-release --set VERSION=v0.1.0
```

Additional helper tasks include `maru run build`, `maru run build-nix`, `maru run install-local`, and `maru run clean`.

## Releases & Dependency Automation

- **CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)):** Runs Python byte-compilation, `unittest` across Python 3.10 / 3.12 / 3.13, CLI smoke checks, shell syntax validation, isolated release packaging + `./scripts/install.sh` smoke testing, JSON manifest validation, and version synchronization checks on pushes to `main` and pull requests.
- **Renovate ([renovate.json](renovate.json)):** Tracks `github-actions` (pinned digests) and `nix` flake inputs.
- **Release Please ([release-please-config.json](release-please-config.json) & [.release-please-manifest.json](.release-please-manifest.json)):** Uses Conventional Commits on `main` to maintain release PRs, `CHANGELOG.md`, `version.txt`, `plugin.json`, `src/local_ai_config.py`, and `flake.nix`.
  - *Repository setting required:* Enable **Settings -> Actions -> General -> Allow GitHub Actions to create and approve pull requests** in GitHub so Release Please can open release PRs.
- **Automated Release Publishing ([.github/workflows/release-please.yml](.github/workflows/release-please.yml) -> [.github/workflows/publish-release.yml](.github/workflows/publish-release.yml)):** When Release Please creates a release, the chained publish workflow runs tests and uploads:
  - Full portable bundles (`local-ai-orchestrator-<tag>.tar.gz` and `local-ai-orchestrator-<tag>.zip`);
  - Standalone Antigravity (`agy`) plugin bundles (`local-ai-orchestrator-plugin-<tag>.tar.gz` and `local-ai-orchestrator-plugin-<tag>.zip`);
  - `SHA256SUMS.txt`.
