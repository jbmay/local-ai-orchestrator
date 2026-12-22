{
  description = "Hardware-agnostic MCP server, CLI tools, agy plugin, and Home Manager module for orchestrating local/LAN AI workers";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { self, nixpkgs }:
    let
      baseVersion = "0.1.0"; # x-release-please-version
      version = self.shortRev or "${baseVersion}-dirty";
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      mkPackages =
        pkgs:
        {
          pythonPackage ? pkgs.python313,
          extraRuntimePackages ? [ ],
          agyPackage ? null,
        }:
        let
          srcDir = ./src;
          piScoutSkill = ./skills/pi-read-only-scout/SKILL.md;
          opencodeOrchestratorPlugin = ./plugins/opencode-orchestrator/orchestrator.js;
          commonInputs = [
            pkgs.bash
            pkgs.coreutils
            pkgs.ripgrep
            pythonPackage
          ] ++ extraRuntimePackages;

          sdkEnvSetup = ''
            sdk_venv="''${LOCAL_AI_SDK_VENV:-''${XDG_DATA_HOME:-$HOME/.local/share}/local-ai-orchestrator/sdk-venv}"
            export LOCAL_AI_SDK_VENV="$sdk_venv"
            for site in "$sdk_venv"/lib/python*/site-packages; do
              if [ -d "$site" ]; then
                export PYTHONPATH="$site''${PYTHONPATH:+:$PYTHONPATH}"
                break
              fi
            done
          '';

          local-ai-mcp = pkgs.writeShellApplication {
            name = "local-ai-mcp";
            runtimeInputs = commonInputs;
            text = ''
              export LOCAL_AI_PI_SCOUT_SKILL="''${LOCAL_AI_PI_SCOUT_SKILL:-${piScoutSkill}}"
              export LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN="''${LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN:-${opencodeOrchestratorPlugin}}"
              ${sdkEnvSetup}
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_mcp.py "$@"
            '';
          };

          local-ai-wake = pkgs.writeShellApplication {
            name = "local-ai-wake";
            runtimeInputs = [
              pkgs.coreutils
              pythonPackage
            ];
            text = ''
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_wake.py "$@"
            '';
          };

          local-ai-worker = pkgs.writeShellApplication {
            name = "local-ai-worker";
            runtimeInputs = commonInputs;
            text = ''
              export LOCAL_AI_PI_SCOUT_SKILL="''${LOCAL_AI_PI_SCOUT_SKILL:-${piScoutSkill}}"
              export LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN="''${LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN:-${opencodeOrchestratorPlugin}}"
              ${sdkEnvSetup}
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_worker.py "$@"
            '';
          };

          local-ai-wave = pkgs.writeShellApplication {
            name = "local-ai-wave";
            runtimeInputs = commonInputs;
            text = ''
              export LOCAL_AI_PI_SCOUT_SKILL="''${LOCAL_AI_PI_SCOUT_SKILL:-${piScoutSkill}}"
              export LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN="''${LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN:-${opencodeOrchestratorPlugin}}"
              ${sdkEnvSetup}
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_wave.py "$@"
            '';
          };

          local-ai-orchestrate = pkgs.writeShellApplication {
            name = "local-ai-orchestrate";
            runtimeInputs = commonInputs ++ [
              pkgs.git
              local-ai-mcp
              local-ai-worker
              local-ai-wave
            ];
            text = ''
              export LOCAL_AI_PI_SCOUT_SKILL="''${LOCAL_AI_PI_SCOUT_SKILL:-${piScoutSkill}}"
              export LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN="''${LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN:-${opencodeOrchestratorPlugin}}"
              ${sdkEnvSetup}
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_orchestrate.py "$@"
            '';
          };

          local-ai-dashboard = pkgs.writeShellApplication {
            name = "local-ai-dashboard";
            runtimeInputs = [
              pkgs.coreutils
              pythonPackage
            ] ++ extraRuntimePackages;
            text = ''
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_dashboard.py "$@"
            '';
          };

          local-ai-benchmark = pkgs.writeShellApplication {
            name = "local-ai-benchmark";
            runtimeInputs = commonInputs;
            text = ''
              export LOCAL_AI_PI_SCOUT_SKILL="''${LOCAL_AI_PI_SCOUT_SKILL:-${piScoutSkill}}"
              export LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN="''${LOCAL_AI_BUNDLED_OPENCODE_ORCHESTRATOR_PLUGIN:-${opencodeOrchestratorPlugin}}"
              ${sdkEnvSetup}
              export PYTHONPATH="${srcDir}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 ${srcDir}/local_ai_benchmark.py "$@"
            '';
          };

          local-ai-sdk-install = pkgs.writeShellApplication {
            name = "local-ai-sdk-install";
            runtimeInputs = [
              pkgs.coreutils
              pkgs.uv
              pythonPackage
            ];
            text = ''
              venv="''${LOCAL_AI_SDK_VENV:-''${XDG_DATA_HOME:-$HOME/.local/share}/local-ai-orchestrator/sdk-venv}"
              mkdir -p "$(dirname "$venv")"
              if [ ! -x "$venv/bin/python" ]; then
                uv venv --python "${pythonPackage}/bin/python3" "$venv"
              fi
              uv pip install --python "$venv/bin/python" --upgrade google-antigravity
              echo "Installed google-antigravity SDK into $venv"
            '';
          };

          agy-delegate = pkgs.writeShellApplication {
            name = "agy-delegate";
            runtimeInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.jq
            ] ++ pkgs.lib.optional (agyPackage != null) agyPackage;
            text = ''
              exec bash ${./bin/agy-delegate} "$@"
            '';
          };

          default = pkgs.symlinkJoin {
            name = "local-ai-orchestrator";
            paths = [
              local-ai-mcp
              local-ai-wake
              local-ai-worker
              local-ai-wave
              local-ai-orchestrate
              local-ai-dashboard
              local-ai-benchmark
              local-ai-sdk-install
              agy-delegate
            ];
          };
        in
        {
          inherit
            local-ai-mcp
            local-ai-wake
            local-ai-worker
            local-ai-wave
            local-ai-orchestrate
            local-ai-dashboard
            local-ai-benchmark
            local-ai-sdk-install
            agy-delegate
            default
            ;
        };
    in
    {
      lib = {
        inherit mkPackages;
      };

      packages = forAllSystems (pkgs: mkPackages pkgs { });

      homeManagerModules = rec {
        local-ai-orchestrator = import ./nix/home-manager-module.nix {
          repoRoot = ./.;
          inherit mkPackages;
        };
        default = local-ai-orchestrator;
      };
    };
}
