#!/usr/bin/env bash
set -euo pipefail

# Portable installer for Linux and macOS (non-NixOS).
# Links CLI/MCP launchers into ~/.local/bin, installs the agy plugin & MCP server,
# installs generic OpenCode agents, plugin & skills, and seeds starter config files if absent.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${LOCAL_AI_BIN_DIR:-$HOME/.local/bin}"
XDG_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
CONFIG_FILE="${LOCAL_AI_CONFIG:-$XDG_CONFIG/local-ai-orchestrator/config.json}"
GEMINI_CONFIG_DIR="${GEMINI_CONFIG_DIR:-$HOME/.gemini/config}"
PLUGIN_DIR="$GEMINI_CONFIG_DIR/plugins/local-ai-orchestrator"
OPENCODE_DIR="$XDG_CONFIG/opencode"
OPENCODE_AGENTS_DIR="$OPENCODE_DIR/agents"
OPENCODE_PLUGINS_DIR="$OPENCODE_DIR/plugins"
OPENCODE_ORCHESTRATOR_CFG="$OPENCODE_DIR/orchestrator.json"
AGENTS_SKILLS_DIR="$HOME/.agents/skills"

PI_PROMPTS_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/prompts"
OPENCODE_COMMANDS_DIR="$OPENCODE_DIR/commands"
INSTALL_GLOBAL_RULES="${LOCAL_AI_INSTALL_GLOBAL_RULES:-0}"

INSTALL_OPENCODE_ORCHESTRATOR="${LOCAL_AI_INSTALL_OPENCODE_ORCHESTRATOR:-1}"
ORCH_PLANNER="${LOCAL_AI_OPENCODE_ORCHESTRATOR_PLANNER:-}"
ORCH_EXECUTOR="${LOCAL_AI_OPENCODE_ORCHESTRATOR_EXECUTOR:-}"
ORCH_PLANNER_ROLE="${LOCAL_AI_OPENCODE_ORCHESTRATOR_PLANNER_ROLE:-}"
ORCH_EXECUTOR_ROLE="${LOCAL_AI_OPENCODE_ORCHESTRATOR_EXECUTOR_ROLE:-}"
ORCH_PLANNER_AGENT="${LOCAL_AI_OPENCODE_ORCHESTRATOR_PLANNER_AGENT:-plan}"
ORCH_EXECUTOR_AGENT="${LOCAL_AI_OPENCODE_ORCHESTRATOR_EXECUTOR_AGENT:-build}"
ORCH_MAX_EXECUTOR_STEPS="${LOCAL_AI_OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS:-25}"
ORCH_MAX_HANDOFFS="${LOCAL_AI_OPENCODE_ORCHESTRATOR_MAX_HANDOFFS:-0}"
ORCH_AUTO_REVIEW="${LOCAL_AI_OPENCODE_ORCHESTRATOR_AUTO_REVIEW:-1}"
ORCH_DEFAULT_ENABLED="${LOCAL_AI_OPENCODE_ORCHESTRATOR_DEFAULT_ENABLED:-0}"
ORCH_FORCE_CONFIG="${LOCAL_AI_OPENCODE_ORCHESTRATOR_FORCE_CONFIG:-0}"

ORCH_EXPLICIT_FIELDS=""
if [ -n "$ORCH_PLANNER" ] || [ -n "$ORCH_PLANNER_ROLE" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},planner"
fi
if [ -n "$ORCH_EXECUTOR" ] || [ -n "$ORCH_EXECUTOR_ROLE" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},executor"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_PLANNER_AGENT:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},plannerAgent"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_EXECUTOR_AGENT:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},executorAgent"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},maxExecutorSteps"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_MAX_HANDOFFS:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},maxHandoffs"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_AUTO_REVIEW:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},autoReview"
fi
if [ -n "${LOCAL_AI_OPENCODE_ORCHESTRATOR_DEFAULT_ENABLED:-}" ]; then
  ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},defaultEnabled"
fi

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options for OpenCode Plan-Execute orchestrator customization:
  --planner <provider/model[#variant]>   Set Planner model spec in orchestrator.json
  --executor <provider/model[#variant]>  Set Executor model spec in orchestrator.json
  --planner-role <role>                  Resolve Planner from roles.<role> in config.json
  --executor-role <role>                 Resolve Executor from roles.<role> in config.json
  --planner-agent <agent>                OpenCode Planner agent name (default: plan)
  --executor-agent <agent>               OpenCode Executor agent name (default: build)
  --max-executor-steps <N>               Scheduled review checkpoint interval (default: 25)
  --max-handoffs <N>                     Max planner<->executor handoffs, 0=unlimited (default: 0)
  --no-auto-review                       Disable automatic review handoff on Executor end
  --default-enabled                      Enable /orchestrate by default in interactive OpenCode
  --force-orchestrator-config            Overwrite existing orchestrator.json with current values
  --skip-opencode-orchestrator           Skip installing OpenCode orchestrator.js and orchestrator.json
  -h, --help                             Show this help message and exit
EOF
}

require_arg() {
  if [ "$#" -lt 2 ] || [ -z "$2" ]; then
    echo "Error: $1 requires a value." >&2
    exit 2
  fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --planner)
      require_arg "$@"
      ORCH_PLANNER="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},planner"
      shift 2
      ;;
    --executor)
      require_arg "$@"
      ORCH_EXECUTOR="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},executor"
      shift 2
      ;;
    --planner-role)
      require_arg "$@"
      ORCH_PLANNER_ROLE="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},planner"
      shift 2
      ;;
    --executor-role)
      require_arg "$@"
      ORCH_EXECUTOR_ROLE="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},executor"
      shift 2
      ;;
    --planner-agent)
      require_arg "$@"
      ORCH_PLANNER_AGENT="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},plannerAgent"
      shift 2
      ;;
    --executor-agent)
      require_arg "$@"
      ORCH_EXECUTOR_AGENT="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},executorAgent"
      shift 2
      ;;
    --max-executor-steps)
      require_arg "$@"
      ORCH_MAX_EXECUTOR_STEPS="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},maxExecutorSteps"
      shift 2
      ;;
    --max-handoffs)
      require_arg "$@"
      ORCH_MAX_HANDOFFS="$2"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},maxHandoffs"
      shift 2
      ;;
    --no-auto-review)
      ORCH_AUTO_REVIEW="0"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},autoReview"
      shift
      ;;
    --default-enabled)
      ORCH_DEFAULT_ENABLED="1"
      ORCH_EXPLICIT_FIELDS="${ORCH_EXPLICIT_FIELDS},defaultEnabled"
      shift
      ;;
    --force-orchestrator-config)
      ORCH_FORCE_CONFIG="1"
      shift
      ;;
    --skip-opencode-orchestrator)
      INSTALL_OPENCODE_ORCHESTRATOR="0"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option '$1'." >&2
      usage >&2
      exit 2
      ;;
  esac
done

mkdir -p "$BIN_DIR" "$(dirname "$CONFIG_FILE")" "$PLUGIN_DIR/skills/local-ai-orchestrator" \
  "$OPENCODE_AGENTS_DIR" "$OPENCODE_PLUGINS_DIR" "$OPENCODE_COMMANDS_DIR" "$PI_PROMPTS_DIR" \
  "$AGENTS_SKILLS_DIR/local-ai-orchestrator" "$AGENTS_SKILLS_DIR/pi-read-only-scout" "$AGENTS_SKILLS_DIR/agy-delegate"

chmod +x "$REPO_ROOT"/bin/local-ai-mcp \
  "$REPO_ROOT"/bin/local-ai-wake \
  "$REPO_ROOT"/bin/local-ai-worker \
  "$REPO_ROOT"/bin/local-ai-wave \
  "$REPO_ROOT"/bin/local-ai-orchestrate \
  "$REPO_ROOT"/bin/local-ai-dashboard \
  "$REPO_ROOT"/bin/local-ai-benchmark \
  "$REPO_ROOT"/bin/local-ai-sdk-install \
  "$REPO_ROOT"/bin/agy-delegate

for tool in local-ai-mcp local-ai-wake local-ai-worker local-ai-wave local-ai-orchestrate local-ai-dashboard local-ai-benchmark local-ai-sdk-install agy-delegate; do
  ln -sfn "$REPO_ROOT/bin/$tool" "$BIN_DIR/$tool"
done

# Install agy plugin files and skills
ln -sfn "$REPO_ROOT/plugin.json" "$PLUGIN_DIR/plugin.json"
if [ "$INSTALL_GLOBAL_RULES" = "1" ]; then
  mkdir -p "$PLUGIN_DIR/rules"
  ln -sfn "$REPO_ROOT/rules/AGENTS.md" "$PLUGIN_DIR/rules/AGENTS.md"
else
  rm -f "$PLUGIN_DIR/rules/AGENTS.md"
fi
ln -sfn "$REPO_ROOT/skills/local-ai-orchestrator/SKILL.md" "$PLUGIN_DIR/skills/local-ai-orchestrator/SKILL.md"
ln -sfn "$REPO_ROOT/skills/local-ai-orchestrator/SKILL.md" "$AGENTS_SKILLS_DIR/local-ai-orchestrator/SKILL.md"
ln -sfn "$REPO_ROOT/skills/pi-read-only-scout/SKILL.md" "$AGENTS_SKILLS_DIR/pi-read-only-scout/SKILL.md"
ln -sfn "$REPO_ROOT/skills/agy-delegate/SKILL.md" "$AGENTS_SKILLS_DIR/agy-delegate/SKILL.md"

# Install /agy slash-command prompt for Pi and OpenCode (local-first -> frontier escalation)
ln -sfn "$REPO_ROOT/prompts/agy.md" "$PI_PROMPTS_DIR/agy.md"
ln -sfn "$REPO_ROOT/prompts/agy.md" "$OPENCODE_COMMANDS_DIR/agy.md"

# Install generic OpenCode agent profiles
ln -sfn "$REPO_ROOT/agents/opencode/local-scout.md" "$OPENCODE_AGENTS_DIR/local-scout.md"
ln -sfn "$REPO_ROOT/agents/opencode/local-worker.md" "$OPENCODE_AGENTS_DIR/local-worker.md"
ln -sfn "$REPO_ROOT/agents/opencode/local-orchestrator.md" "$OPENCODE_AGENTS_DIR/local-orchestrator.md"

# Seed starter config if missing
if [ ! -e "$CONFIG_FILE" ]; then
  cp "$REPO_ROOT/examples/config.single-host.json" "$CONFIG_FILE"
  echo "Created starter config at $CONFIG_FILE (edit endpoints and models for your hardware)."
else
  echo "Keeping existing config at $CONFIG_FILE."
fi

# Install OpenCode Plan-Execute orchestrator plugin and optional defaults
if [ "$INSTALL_OPENCODE_ORCHESTRATOR" = "1" ]; then
  plugin_src="$REPO_ROOT/plugins/opencode-orchestrator/orchestrator.js"
  if [ -L "$OPENCODE_PLUGINS_DIR/orchestrator.js" ] || [ ! -f "$OPENCODE_PLUGINS_DIR/orchestrator.js" ] || ! cmp -s "$plugin_src" "$OPENCODE_PLUGINS_DIR/orchestrator.js"; then
    plugin_tmp=$(mktemp "$OPENCODE_PLUGINS_DIR/orchestrator.js.XXXXXX")
    cp "$plugin_src" "$plugin_tmp"
    chmod 644 "$plugin_tmp"
    mv "$plugin_tmp" "$OPENCODE_PLUGINS_DIR/orchestrator.js"
  fi

  python3 - "$CONFIG_FILE" "$OPENCODE_ORCHESTRATOR_CFG" \
    "$ORCH_PLANNER" "$ORCH_EXECUTOR" "$ORCH_PLANNER_ROLE" "$ORCH_EXECUTOR_ROLE" \
    "$ORCH_PLANNER_AGENT" "$ORCH_EXECUTOR_AGENT" "$ORCH_MAX_EXECUTOR_STEPS" \
    "$ORCH_MAX_HANDOFFS" "$ORCH_AUTO_REVIEW" "$ORCH_DEFAULT_ENABLED" \
    "$ORCH_FORCE_CONFIG" "$ORCH_EXPLICIT_FIELDS" <<'PY'
import json
import sys
from pathlib import Path

(
    config_file_str,
    orch_cfg_str,
    planner_spec,
    executor_spec,
    planner_role,
    executor_role,
    planner_agent,
    executor_agent,
    max_executor_steps_str,
    max_handoffs_str,
    auto_review_str,
    default_enabled_str,
    force_str,
    explicit_fields_raw,
) = sys.argv[1:15]

orch_cfg_path = Path(orch_cfg_str)
force = force_str == "1"
explicit_fields = {f for f in explicit_fields_raw.split(",") if f}

try:
    max_executor_steps = int(max_executor_steps_str)
    if max_executor_steps < 0:
        raise ValueError
except ValueError:
    print(f"Error: --max-executor-steps must be a non-negative integer, got {max_executor_steps_str!r}.", file=sys.stderr)
    sys.exit(2)

try:
    max_handoffs = int(max_handoffs_str)
    if max_handoffs < 0:
        raise ValueError
except ValueError:
    print(f"Error: --max-handoffs must be a non-negative integer, got {max_handoffs_str!r}.", file=sys.stderr)
    sys.exit(2)

def resolve_role_spec(role_name: str, cfg_path: Path) -> str:
    if not cfg_path.is_file():
        print(f"Error: cannot resolve role '{role_name}'; config file not found at {cfg_path}.", file=sys.stderr)
        sys.exit(2)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    roles = raw.get("roles") if isinstance(raw, dict) else None
    if not isinstance(roles, dict) or role_name not in roles or not isinstance(roles[role_name], dict):
        avail = ", ".join(sorted(roles.keys())) if isinstance(roles, dict) else "(none)"
        print(f"Error: role '{role_name}' not found in {cfg_path}. Available roles: {avail}.", file=sys.stderr)
        sys.exit(2)
    role_obj = roles[role_name]
    provider = str(role_obj.get("provider") or role_obj.get("endpoint") or "").strip()
    model = str(role_obj.get("model") or "").strip()
    effort = str(role_obj.get("default_effort") or "").strip()
    if not provider or not model:
        print(f"Error: role '{role_name}' in {cfg_path} is missing endpoint/provider or model.", file=sys.stderr)
        sys.exit(2)
    return f"{provider}/{model}#{effort}" if effort else f"{provider}/{model}"

cfg_path_obj = Path(config_file_str)
if not planner_spec and planner_role:
    planner_spec = resolve_role_spec(planner_role, cfg_path_obj)
if not executor_spec and executor_role:
    executor_spec = resolve_role_spec(executor_role, cfg_path_obj)

exists_regular = orch_cfg_path.exists() and not orch_cfg_path.is_symlink()
if exists_regular and not force and not explicit_fields:
    print(f"Keeping existing OpenCode orchestrator config at {orch_cfg_path}.")
    sys.exit(0)

defaults = {
    "defaultEnabled": default_enabled_str == "1",
    "planner": planner_spec or None,
    "executor": executor_spec or None,
    "plannerAgent": planner_agent,
    "executorAgent": executor_agent,
    "autoReview": auto_review_str == "1",
    "maxHandoffs": max_handoffs,
    "maxExecutorSteps": max_executor_steps,
}

if exists_regular and not force:
    try:
        data = json.loads(orch_cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    for k, v in defaults.items():
        if k in explicit_fields or k not in data:
            data[k] = v
else:
    data = defaults

tmp = orch_cfg_path.with_name(orch_cfg_path.name + ".tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
tmp.chmod(0o644)
tmp.replace(orch_cfg_path)
action = "Updated" if exists_regular and not force else "Wrote"
print(f"{action} OpenCode orchestrator config at {orch_cfg_path}.")
PY
fi

# Register MCP server and plugin import manifest in ~/.gemini/config using Python 3 stdlib
python3 - "$GEMINI_CONFIG_DIR" "$BIN_DIR/local-ai-mcp" "$INSTALL_GLOBAL_RULES" <<'PY'
import datetime
import json
import sys
from pathlib import Path

gemini_dir = Path(sys.argv[1])
mcp_cmd = sys.argv[2]
install_global_rules = sys.argv[3] == "1"

mcp_path = gemini_dir / "mcp_config.json"
mcp_data = json.loads(mcp_path.read_text(encoding="utf-8")) if mcp_path.is_file() and mcp_path.stat().st_size else {}
mcp_data.setdefault("mcpServers", {})["local-ai-workers"] = {"command": mcp_cmd, "args": []}
mcp_path.write_text(json.dumps(mcp_data, indent=2) + "\n", encoding="utf-8")

manifest_path = gemini_dir / "import_manifest.json"
manifest_data = (
    json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest_path.is_file() and manifest_path.stat().st_size
    else {"imports": []}
)
imports = [item for item in manifest_data.get("imports", []) if item.get("name") != "local-ai-orchestrator"]
existing_ts = next(
    (item.get("importedAt") for item in manifest_data.get("imports", []) if item.get("name") == "local-ai-orchestrator"),
    datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
)
components = ["rules", "skills"] if install_global_rules else ["skills"]
imports.append(
    {
        "name": "local-ai-orchestrator",
        "source": "local",
        "importedAt": existing_ts,
        "components": components,
    }
)
manifest_data["imports"] = imports
manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
PY

echo "Installed local-ai-orchestrator:"
echo "  CLI/MCP binaries: $BIN_DIR/{local-ai-mcp,local-ai-wake,local-ai-worker,local-ai-wave,local-ai-orchestrate,local-ai-dashboard,local-ai-benchmark,local-ai-sdk-install,agy-delegate}"
echo "  agy plugin:       $PLUGIN_DIR"
echo "  OpenCode agents:  $OPENCODE_AGENTS_DIR/local-{scout,worker,orchestrator}.md"
if [ "$INSTALL_OPENCODE_ORCHESTRATOR" = "1" ]; then
  echo "  OpenCode plugin:  $OPENCODE_PLUGINS_DIR/orchestrator.js"
  echo "  Orch. defaults:   $OPENCODE_ORCHESTRATOR_CFG"
fi
echo "  Config:           $CONFIG_FILE"
echo ""
echo "Next steps:"
echo "  1. Ensure $BIN_DIR is on your PATH."
echo "  2. Edit $CONFIG_FILE with your endpoint URL(s) and model ID(s)."
echo "  3. Verify with: local-ai-worker --status && agy mcp list && agy plugin list"
