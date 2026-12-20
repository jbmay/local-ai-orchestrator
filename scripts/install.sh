#!/usr/bin/env bash
set -euo pipefail

# Portable installer for Linux and macOS (non-NixOS).
# Links CLI/MCP launchers into ~/.local/bin, installs the agy plugin & MCP server,
# installs generic OpenCode agents & skills, and seeds a starter config.json if absent.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${LOCAL_AI_BIN_DIR:-$HOME/.local/bin}"
XDG_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
CONFIG_FILE="${LOCAL_AI_CONFIG:-$XDG_CONFIG/local-ai-orchestrator/config.json}"
GEMINI_CONFIG_DIR="${GEMINI_CONFIG_DIR:-$HOME/.gemini/config}"
PLUGIN_DIR="$GEMINI_CONFIG_DIR/plugins/local-ai-orchestrator"
OPENCODE_AGENTS_DIR="$XDG_CONFIG/opencode/agents"
AGENTS_SKILLS_DIR="$HOME/.agents/skills"

PI_PROMPTS_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/prompts"
OPENCODE_COMMANDS_DIR="$XDG_CONFIG/opencode/commands"
INSTALL_GLOBAL_RULES="${LOCAL_AI_INSTALL_GLOBAL_RULES:-0}"

mkdir -p "$BIN_DIR" "$(dirname "$CONFIG_FILE")" "$PLUGIN_DIR/skills/local-ai-orchestrator" \
  "$OPENCODE_AGENTS_DIR" "$OPENCODE_COMMANDS_DIR" "$PI_PROMPTS_DIR" \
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
echo "  Config:           $CONFIG_FILE"
echo ""
echo "Next steps:"
echo "  1. Ensure $BIN_DIR is on your PATH."
echo "  2. Edit $CONFIG_FILE with your endpoint URL(s) and model ID(s)."
echo "  3. Verify with: local-ai-worker --status && agy mcp list && agy plugin list"
