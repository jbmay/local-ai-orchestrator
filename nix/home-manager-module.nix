{ repoRoot, mkPackages }:
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.programs.local-ai-orchestrator;

  wakeSubmodule = lib.types.submodule {
    options = {
      type = lib.mkOption {
        type = lib.types.enum [
          "upsnap"
          "command"
        ];
        default = "upsnap";
        description = "Wake mechanism for this endpoint ('upsnap' PocketBase API or custom 'command').";
      };
      env_file = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Path to a mode-0600 env file containing UpSnap credentials (kept outside Nix/git).";
      };
      url = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional UpSnap base URL (can also be supplied via env_file).";
      };
      device_ip = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional device IP used to match the target in UpSnap.";
      };
      device_id = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional explicit UpSnap device ID.";
      };
      device_name = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional UpSnap device name.";
      };
      auth_collection = lib.mkOption {
        type = lib.types.str;
        default = "users";
        description = "PocketBase auth collection for UpSnap ('users' or '_superusers').";
      };
      command = lib.mkOption {
        type = lib.types.nullOr (lib.types.either lib.types.str (lib.types.listOf lib.types.str));
        default = null;
        description = "Command string or argv list executed when type = 'command'.";
      };
      timeout_seconds = lib.mkOption {
        type = lib.types.int;
        default = 120;
        description = "Maximum seconds to wait for the endpoint to become reachable after waking.";
      };
      poll_interval_seconds = lib.mkOption {
        type = lib.types.int;
        default = 3;
        description = "Seconds between reachability checks after sending a wake request.";
      };
    };
  };

  endpointSubmodule = lib.types.submodule {
    options = {
      url = lib.mkOption {
        type = lib.types.str;
        description = "Base URL of the inference endpoint (e.g. http://127.0.0.1:8080).";
      };
      api = lib.mkOption {
        type = lib.types.enum [
          "llama-swap"
          "openai"
        ];
        default = "openai";
        description = "Endpoint management API style ('llama-swap' enables /running probes and /upstream/{model}/health pre-warming).";
      };
      api_key = lib.mkOption {
        type = lib.types.str;
        default = "local";
        description = "Static OpenAI-compatible API key (use api_key_env for real secrets).";
      };
      api_key_env = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional environment variable name holding a Bearer API key.";
      };
      prewarm_path = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional override for the pre-warm path template (defaults to /upstream/{model}/health for llama-swap).";
      };
      mutually_exclusive_models = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Whether switching models on this endpoint evicts the currently resident model.";
      };
      contention_factor = lib.mkOption {
        type = lib.types.float;
        default = 0.45;
        description = "Per-additional-slot slowdown factor (1 + c*(k-1)) used by the EFT work-stealing scheduler.";
      };
      description = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "Human-readable hardware/endpoint description surfaced via local_ai_status.";
      };
      wake = lib.mkOption {
        type = lib.types.nullOr wakeSubmodule;
        default = null;
        description = "Optional Wake-on-LAN / on-demand boot configuration for this endpoint.";
      };
    };
  };

  roleSubmodule = lib.types.submodule (
    { name, config, ... }:
    {
      options = {
        endpoint = lib.mkOption {
          type = lib.types.str;
          description = "Key in programs.local-ai-orchestrator.endpoints hosting this role.";
        };
        provider = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          description = "OpenCode/Pi provider name (defaults to endpoint name).";
        };
        model = lib.mkOption {
          type = lib.types.str;
          description = "Model ID served by the endpoint for this role.";
        };
        mode = lib.mkOption {
          type = lib.types.enum [
            "read-only"
            "edit"
          ];
          default = "edit";
          description = "Permission profile for this role ('read-only' scout or 'edit' worker).";
        };
        max_concurrency = lib.mkOption {
          type = lib.types.int;
          default = 1;
          description = "Maximum parallel sessions allowed for this role.";
        };
        context_window = lib.mkOption {
          type = lib.types.int;
          default = 65536;
          description = "Context window token budget for this role's model.";
        };
        max_tokens = lib.mkOption {
          type = lib.types.int;
          default = 32768;
          description = "Maximum output tokens per completion.";
        };
        compaction_threshold = lib.mkOption {
          type = lib.types.nullOr lib.types.int;
          default = null;
          description = "Optional compaction token threshold for the SDK backend.";
        };
        max_steps = lib.mkOption {
          type = lib.types.nullOr lib.types.int;
          default = null;
          description = "Optional maximum agent tool/model steps.";
        };
        reasoning = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Whether the model supports reasoning effort variants.";
        };
        default_effort = lib.mkOption {
          type = lib.types.enum [
            "low"
            "medium"
            "high"
            "xhigh"
          ];
          default = "medium";
          description = "Default reasoning effort level for this role.";
        };
        opencode_agent = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          description = "OpenCode agent name (defaults to 'local-scout' for read-only and 'local-worker' for edit).";
        };
        description = lib.mkOption {
          type = lib.types.str;
          default = "";
          description = "Human-readable role summary surfaced via local_ai_status.";
        };
        system_instructions = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          description = "Optional custom system instructions override for Pi/SDK backends.";
        };
        timeout_seconds = lib.mkOption {
          type = lib.types.nullOr lib.types.int;
          default = null;
          description = "Optional per-role default execution timeout in seconds (falls back to defaultTimeoutSeconds).";
        };
      };
    }
  );

  stripNulls = attrs: lib.filterAttrs (_: v: v != null) attrs;

  normalizeEndpoint =
    ep:
    stripNulls {
      inherit (ep)
        url
        api
        api_key
        api_key_env
        mutually_exclusive_models
        contention_factor
        description
        ;
      prewarm_path =
        if ep.prewarm_path != null then
          ep.prewarm_path
        else if ep.api == "llama-swap" then
          "/upstream/{model}/health"
        else
          null;
      wake = if ep.wake == null then null else stripNulls ep.wake;
    };

  normalizeRole =
    role:
    stripNulls {
      inherit (role)
        endpoint
        provider
        model
        mode
        max_concurrency
        context_window
        max_tokens
        compaction_threshold
        max_steps
        reasoning
        default_effort
        opencode_agent
        description
        system_instructions
        timeout_seconds
        ;
    };

  configData = stripNulls {
    default_backend = cfg.defaultBackend;
    max_output_chars = cfg.maxOutputChars;
    default_timeout_seconds = cfg.defaultTimeoutSeconds;
    max_timeout_seconds = cfg.maxTimeoutSeconds;
    prewarm_timeout_seconds = cfg.prewarmTimeoutSeconds;
    provider_timeout_seconds = cfg.providerTimeoutSeconds;
    state_db = cfg.stateDbPath;
    dashboard = stripNulls {
      host_id = cfg.dashboard.hostId;
      push_url = cfg.dashboard.pushUrl;
      token_env = cfg.dashboard.tokenEnv;
      token_file = cfg.dashboard.tokenFile;
      metadata_only = cfg.dashboard.metadataOnly;
      push_interval_ms = cfg.dashboard.pushIntervalMs;
      heartbeat_seconds = cfg.dashboard.heartbeatSeconds;
      max_session_event_bytes = cfg.dashboard.maxSessionEventBytes;
      max_finished_rows = cfg.dashboard.maxFinishedRows;
      listen_host = cfg.dashboard.listenHost;
      listen_port = cfg.dashboard.listenPort;
    };
    endpoints = lib.mapAttrs (_: normalizeEndpoint) cfg.endpoints;
    roles = lib.mapAttrs (_: normalizeRole) cfg.roles;
  };

  openaiBaseUrl =
    url:
    let
      trimmed = lib.removeSuffix "/" url;
    in
    if lib.hasSuffix "/v1" trimmed then trimmed else "${trimmed}/v1";

  # Group configured roles by provider so OpenCode & Pi provider definitions are
  # derived automatically from the single declarative endpoints/roles config.
  groupedProviders = lib.foldl' (
    acc: roleName:
    let
      role = cfg.roles.${roleName};
      ep = cfg.endpoints.${role.endpoint};
      provName = if role.provider != null then role.provider else role.endpoint;
      existing = acc.${provName} or {
        name = if ep.description != "" then ep.description else provName;
        baseUrl = openaiBaseUrl ep.url;
        apiKey = ep.api_key;
        models = { };
      };
    in
    acc
    // {
      ${provName} = existing // {
        models = existing.models // {
          ${role.model} = {
            name =
              if role.description != "" then "${role.model} (${role.description})" else "${role.model} (${provName})";
            context = role.context_window;
            maxOutput = role.max_tokens;
            reasoning = role.reasoning;
          };
        };
      };
    }
  ) { } (builtins.attrNames cfg.roles);

  opencodeProviders = lib.mapAttrs (_: p: {
    npm = "@ai-sdk/openai-compatible";
    inherit (p) name;
    options = {
      baseURL = p.baseUrl;
      apiKey = p.apiKey;
      timeout = cfg.providerTimeoutSeconds * 1000;
    };
    models = lib.mapAttrs (
      _: m:
      {
        inherit (m) name reasoning;
        tool_call = true;
        temperature = false;
        modalities = {
          input = [ "text" ];
          output = [ "text" ];
        };
        limit = {
          context = m.context;
          output = m.maxOutput;
        };
      }
      // lib.optionalAttrs m.reasoning {
        interleaved = {
          field = "reasoning_content";
        };
        variants = {
          low.reasoningEffort = "low";
          medium.reasoningEffort = "medium";
          high.reasoningEffort = "high";
          xhigh.reasoningEffort = "xhigh";
        };
      }
    ) p.models;
  }) groupedProviders;

  piProviders = lib.mapAttrs (_: p: {
    inherit (p) baseUrl apiKey;
    api = "openai-completions";
    models = lib.mapAttrsToList (id: m: {
      inherit id;
      inherit (m) name reasoning;
      input = [ "text" ];
      cost = {
        input = 0;
        output = 0;
        cacheRead = 0;
        cacheWrite = 0;
      };
      contextWindow = m.context;
      maxTokens = m.maxOutput;
    }) p.models;
  }) groupedProviders;

  piProvidersJson = pkgs.writeText "local-ai-orchestrator-pi-providers.json" (
    builtins.toJSON piProviders
  );

  resolveRoleModelSpec =
    roleName:
    let
      role = cfg.roles.${roleName};
      provName = if role.provider != null then role.provider else role.endpoint;
    in
    "${provName}/${role.model}#${role.default_effort}";

  effectiveOrchestratorPlanner =
    if cfg.opencodeOrchestrator.planner != null then
      cfg.opencodeOrchestrator.planner
    else if cfg.opencodeOrchestrator.plannerRole != null && builtins.hasAttr cfg.opencodeOrchestrator.plannerRole cfg.roles then
      resolveRoleModelSpec cfg.opencodeOrchestrator.plannerRole
    else
      null;

  effectiveOrchestratorExecutor =
    if cfg.opencodeOrchestrator.executor != null then
      cfg.opencodeOrchestrator.executor
    else if cfg.opencodeOrchestrator.executorRole != null && builtins.hasAttr cfg.opencodeOrchestrator.executorRole cfg.roles then
      resolveRoleModelSpec cfg.opencodeOrchestrator.executorRole
    else
      null;

  opencodeOrchestratorDefaultsJson = builtins.toJSON (
    stripNulls {
      defaultEnabled = cfg.opencodeOrchestrator.defaultEnabled;
      planner = effectiveOrchestratorPlanner;
      executor = effectiveOrchestratorExecutor;
      plannerAgent = cfg.opencodeOrchestrator.plannerAgent;
      executorAgent = cfg.opencodeOrchestrator.executorAgent;
      autoReview = cfg.opencodeOrchestrator.autoReview;
      maxHandoffs = cfg.opencodeOrchestrator.maxHandoffs;
      maxExecutorSteps = cfg.opencodeOrchestrator.maxExecutorSteps;
    }
  );

  builtPackages = mkPackages pkgs {
    inherit (cfg) pythonPackage extraRuntimePackages agyPackage;
  };

  effectiveMcpClientTimeout =
    if cfg.mcpClientTimeoutSeconds != null then
      cfg.mcpClientTimeoutSeconds
    else
      cfg.maxTimeoutSeconds + 60;

  pluginComponentsJson = builtins.toJSON (
    lib.optionals cfg.installGlobalRules [ "rules" ] ++ [ "skills" ]
  );
in
{
  options.programs.local-ai-orchestrator = {
    enable = lib.mkEnableOption "hardware-agnostic local AI multi-agent orchestrator";

    defaultBackend = lib.mkOption {
      type = lib.types.enum [
        "opencode"
        "pi"
        "sdk"
      ];
      default = "opencode";
      description = "Default sub-agent execution backend.";
    };

    maxOutputChars = lib.mkOption {
      type = lib.types.int;
      default = 12000;
      description = "Maximum sanitized output characters returned per MCP tool response.";
    };

    defaultTimeoutSeconds = lib.mkOption {
      type = lib.types.int;
      default = 1800;
      description = "Default execution timeout in seconds for MCP/CLI worker runs.";
    };

    maxTimeoutSeconds = lib.mkOption {
      type = lib.types.int;
      default = 3600;
      description = "Maximum allowed execution timeout in seconds for MCP/CLI worker runs.";
    };

    prewarmTimeoutSeconds = lib.mkOption {
      type = lib.types.int;
      default = 600;
      description = "Maximum seconds to wait for a llama-swap model pre-warm request.";
    };

    providerTimeoutSeconds = lib.mkOption {
      type = lib.types.int;
      default = 3600;
      description = "Per-request HTTP timeout in seconds configured on generated OpenCode providers.";
    };

    mcpClientTimeoutSeconds = lib.mkOption {
      type = lib.types.nullOr lib.types.int;
      default = null;
      description = "Client-side MCP tool-call timeout (timeoutSeconds) written to ~/.gemini/config/mcp_config.json (defaults to maxTimeoutSeconds + 60; set to -1 to disable client timeout).";
    };

    stateDbPath = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional path to the durable SQLite session state DB (defaults to ~/.local/state/local-ai-orchestrator/sessions.db).";
    };

    pythonPackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.python313;
      description = "Python interpreter used by the wrapped CLI and MCP scripts.";
    };

    extraRuntimePackages = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = [ ];
      description = "Extra runtime packages (e.g. opencode, pi, uv) placed on PATH for the MCP/CLI wrappers.";
    };

    agyPackage = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Optional antigravity-cli package injected onto PATH for the agy-delegate wrapper.";
    };

    configureAgyDelegate = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install agy-delegate, the agy-delegate skill, and /agy slash-command prompts for Pi/OpenCode.";
    };

    installCliPackages = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install local-ai-mcp, local-ai-wake, local-ai-worker, local-ai-wave, local-ai-orchestrate, local-ai-dashboard, local-ai-benchmark, local-ai-sdk-install, and (if enabled) agy-delegate into home.packages.";
    };

    dashboard = {
      hostId = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Explicit host identifier reported to the central dashboard hub (defaults to system hostname).";
      };
      pushUrl = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Optional base URL of a central local-ai-dashboard hub to push session telemetry to.";
      };
      tokenEnv = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = "LOCAL_AI_DASHBOARD_TOKEN";
        description = "Environment variable name holding the bearer token for pushing telemetry to the hub.";
      };
      tokenFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Path to a mode-0600 env or secret file holding the hub ingest bearer token.";
      };
      metadataOnly = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "When true, push only session status/metrics to the hub and omit prompts and live transcript text.";
      };
      pushIntervalMs = lib.mkOption {
        type = lib.types.int;
        default = 250;
        description = "Batch interval in milliseconds for outbound hub telemetry pushes.";
      };
      heartbeatSeconds = lib.mkOption {
        type = lib.types.int;
        default = 15;
        description = "Heartbeat interval in seconds for active sessions pushed to the hub.";
      };
      maxSessionEventBytes = lib.mkOption {
        type = lib.types.int;
        default = 8388608;
        description = "Maximum live transcript event bytes retained per session in SQLite.";
      };
      maxFinishedRows = lib.mkOption {
        type = lib.types.int;
        default = 100;
        description = "Maximum finished sessions retained in the local SQLite store.";
      };
      listenHost = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = "Default bind address for local-ai-dashboard in local mode.";
      };
      listenPort = lib.mkOption {
        type = lib.types.int;
        default = 8420;
        description = "Default listen port for local-ai-dashboard.";
      };
      localService = {
        enable = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "Run a systemd user service for the local workstation dashboard (Linux only).";
        };
        host = lib.mkOption {
          type = lib.types.str;
          default = "127.0.0.1";
          description = "Bind address for the local-ai-dashboard systemd user service.";
        };
        port = lib.mkOption {
          type = lib.types.int;
          default = 8420;
          description = "Listen port for the local-ai-dashboard systemd user service.";
        };
      };
    };

    configureAgy = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install the agy plugin, skills, and merge local-ai-workers into ~/.gemini/config/mcp_config.json and import_manifest.json (global rules/AGENTS.md installation is separately controlled by installGlobalRules).";
    };

    installGlobalRules = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Install rules/AGENTS.md globally into ~/.gemini/config/plugins/local-ai-orchestrator/rules/AGENTS.md and import the 'rules' plugin component. Keep false (default) so local-ai-workers is only used when a project's AGENTS.md/rules or the user explicitly requests it.";
    };

    configureOpencode = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install generic OpenCode agents (local-scout, local-worker, local-orchestrator) and configure OpenCode providers.";
    };

    manageOpencodeJson = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Manage ~/.config/opencode/opencode.json with providers derived from endpoints/roles.";
    };

    opencodeOrchestrator = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Install the single-session Plan-Execute OpenCode orchestrator plugin (~/.config/opencode/plugins/orchestrator.js) when configureOpencode is enabled.";
      };
      defaultEnabled = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Whether /orchestrate Plan-Execute mode starts enabled automatically for new interactive OpenCode sessions.";
      };
      planner = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Explicit Planner model spec (provider/model[#variant]) written to orchestrator.json; overrides plannerRole if set.";
      };
      executor = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Explicit Executor model spec (provider/model[#variant]) written to orchestrator.json; overrides executorRole if set.";
      };
      plannerRole = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Configured role name in programs.local-ai-orchestrator.roles to resolve as the Planner model spec.";
      };
      executorRole = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Configured role name in programs.local-ai-orchestrator.roles to resolve as the Executor model spec.";
      };
      plannerAgent = lib.mkOption {
        type = lib.types.str;
        default = "plan";
        description = "OpenCode agent name used during the Planner phase.";
      };
      executorAgent = lib.mkOption {
        type = lib.types.str;
        default = "build";
        description = "OpenCode agent name used during the Executor phase.";
      };
      autoReview = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Automatically return control to the Planner for review when an Executor turn ends without enter_plan_mode.";
      };
      maxHandoffs = lib.mkOption {
        type = lib.types.int;
        default = 0;
        description = "Maximum Planner<->Executor handoffs per request (0 = unlimited).";
      };
      maxExecutorSteps = lib.mkOption {
        type = lib.types.int;
        default = 25;
        description = "Scheduled Planner review checkpoint interval in Executor steps (0 disables).";
      };
      manageConfig = lib.mkOption {
        type = lib.types.enum [
          "seed"
          "force"
          "none"
        ];
        default = "seed";
        description = "How to manage ~/.config/opencode/orchestrator.json: 'seed' writes defaults only when missing (keeping '/orchestrate ... --save' writable), 'force' keeps it declarative, 'none' skips writing it.";
      };
    };

    configurePi = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Install pi-read-only-scout skill and merge configured providers into ~/.pi/agent/models.json.";
    };

    endpoints = lib.mkOption {
      type = lib.types.attrsOf endpointSubmodule;
      default = { };
      description = "Named local/LAN OpenAI-compatible or llama-swap inference endpoints.";
    };

    roles = lib.mkOption {
      type = lib.types.attrsOf roleSubmodule;
      default = { };
      description = "Named worker/scout roles mapped to endpoints and models.";
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        assertions = [
          {
            assertion =
              cfg.opencodeOrchestrator.plannerRole == null
              || builtins.hasAttr cfg.opencodeOrchestrator.plannerRole cfg.roles;
            message = "programs.local-ai-orchestrator.opencodeOrchestrator.plannerRole ('${toString cfg.opencodeOrchestrator.plannerRole}') must reference a defined key in programs.local-ai-orchestrator.roles.";
          }
          {
            assertion =
              cfg.opencodeOrchestrator.executorRole == null
              || builtins.hasAttr cfg.opencodeOrchestrator.executorRole cfg.roles;
            message = "programs.local-ai-orchestrator.opencodeOrchestrator.executorRole ('${toString cfg.opencodeOrchestrator.executorRole}') must reference a defined key in programs.local-ai-orchestrator.roles.";
          }
        ];

        xdg.configFile."local-ai-orchestrator/config.json".text = builtins.toJSON configData;
      }

      (lib.mkIf cfg.installCliPackages {
        home.packages = [
          builtPackages.local-ai-mcp
          builtPackages.local-ai-wake
          builtPackages.local-ai-worker
          builtPackages.local-ai-wave
          builtPackages.local-ai-orchestrate
          builtPackages.local-ai-dashboard
          builtPackages.local-ai-benchmark
          builtPackages.local-ai-sdk-install
        ] ++ lib.optional cfg.configureAgyDelegate builtPackages.agy-delegate;
      })

      (lib.mkIf (cfg.dashboard.localService.enable && pkgs.stdenv.isLinux) {
        systemd.user.services.local-ai-dashboard = {
          Unit = {
            Description = "Local AI Orchestrator Dashboard";
            After = [ "network-online.target" ];
          };
          Service = {
            ExecStart = "${builtPackages.local-ai-dashboard}/bin/local-ai-dashboard --mode local --host ${lib.escapeShellArg cfg.dashboard.localService.host} --port ${toString cfg.dashboard.localService.port}";
            Restart = "on-failure";
            RestartSec = 5;
          };
          Install = {
            WantedBy = [ "default.target" ];
          };
        };
      })

      (lib.mkIf cfg.configureAgyDelegate {
        home.file.".agents/skills/agy-delegate/SKILL.md".source =
          "${repoRoot}/skills/agy-delegate/SKILL.md";
      })

      (lib.mkIf (cfg.configureAgyDelegate && cfg.configurePi) {
        home.file.".pi/agent/prompts/agy.md".source = "${repoRoot}/prompts/agy.md";
      })

      (lib.mkIf (cfg.configureAgyDelegate && cfg.configureOpencode) {
        xdg.configFile."opencode/commands/agy.md".source = "${repoRoot}/prompts/agy.md";
      })

      (lib.mkIf cfg.configureOpencode {
        xdg.configFile."opencode/agents/local-scout.md".source = "${repoRoot}/agents/opencode/local-scout.md";
        xdg.configFile."opencode/agents/local-worker.md".source = "${repoRoot}/agents/opencode/local-worker.md";
        xdg.configFile."opencode/agents/local-orchestrator.md".source = "${repoRoot}/agents/opencode/local-orchestrator.md";
      })

      (lib.mkIf (cfg.configureOpencode && cfg.manageOpencodeJson && groupedProviders != { }) {
        xdg.configFile."opencode/opencode.json".text = builtins.toJSON {
          "$schema" = "https://opencode.ai/config.json";
          provider = opencodeProviders;
        };
      })

      (lib.mkIf (cfg.configureOpencode && cfg.opencodeOrchestrator.enable) {
        home.activation.localAiOrchestratorOpencodePlugin = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          opencode_dir="''${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
          plugin_dir="$opencode_dir/plugins"
          plugin_target="$plugin_dir/orchestrator.js"
          plugin_src=${lib.escapeShellArg "${repoRoot}/plugins/opencode-orchestrator/orchestrator.js"}
          cfg_target="$opencode_dir/orchestrator.json"
          if [ -n "''${DRY_RUN:-}" ]; then
            echo "Would install OpenCode orchestrator plugin to $plugin_target (manageConfig=${cfg.opencodeOrchestrator.manageConfig})"
          else
            (
              ${pkgs.coreutils}/bin/mkdir -p "$plugin_dir"
              if [ -L "$plugin_target" ] || [ ! -f "$plugin_target" ] || ! ${pkgs.diffutils}/bin/cmp -s "$plugin_src" "$plugin_target"; then
                tmp=$(${pkgs.coreutils}/bin/mktemp "$plugin_target.XXXXXX")
                trap '${pkgs.coreutils}/bin/rm -f "$tmp"' EXIT
                ${pkgs.coreutils}/bin/cp "$plugin_src" "$tmp"
                ${pkgs.coreutils}/bin/chmod 644 "$tmp"
                ${pkgs.coreutils}/bin/mv "$tmp" "$plugin_target"
              fi
            )
            ${lib.optionalString (cfg.opencodeOrchestrator.manageConfig == "seed") ''
              if [ -L "$cfg_target" ] || [ ! -e "$cfg_target" ]; then
                (
                  ${pkgs.coreutils}/bin/mkdir -p "$opencode_dir"
                  tmp=$(${pkgs.coreutils}/bin/mktemp "$cfg_target.XXXXXX")
                  trap '${pkgs.coreutils}/bin/rm -f "$tmp"' EXIT
                  printf '%s\n' ${lib.escapeShellArg opencodeOrchestratorDefaultsJson} > "$tmp"
                  ${pkgs.coreutils}/bin/chmod 644 "$tmp"
                  ${pkgs.coreutils}/bin/mv "$tmp" "$cfg_target"
                )
              fi
            ''}
            ${lib.optionalString (cfg.opencodeOrchestrator.manageConfig == "force") ''
              (
                ${pkgs.coreutils}/bin/mkdir -p "$opencode_dir"
                tmp=$(${pkgs.coreutils}/bin/mktemp "$cfg_target.XXXXXX")
                trap '${pkgs.coreutils}/bin/rm -f "$tmp"' EXIT
                printf '%s\n' ${lib.escapeShellArg opencodeOrchestratorDefaultsJson} > "$tmp"
                ${pkgs.coreutils}/bin/chmod 644 "$tmp"
                if [ -L "$cfg_target" ] || [ ! -f "$cfg_target" ] || ! ${pkgs.diffutils}/bin/cmp -s "$tmp" "$cfg_target"; then
                  ${pkgs.coreutils}/bin/mv "$tmp" "$cfg_target"
                fi
              )
            ''}
          fi
        '';
      })

      (lib.mkIf cfg.configureAgy {
        home.file.".gemini/config/plugins/local-ai-orchestrator/plugin.json".source =
          "${repoRoot}/plugin.json";
        home.file.".gemini/config/plugins/local-ai-orchestrator/skills/local-ai-orchestrator/SKILL.md".source =
          "${repoRoot}/skills/local-ai-orchestrator/SKILL.md";
        home.file.".agents/skills/local-ai-orchestrator/SKILL.md".source =
          "${repoRoot}/skills/local-ai-orchestrator/SKILL.md";

        home.activation.localAiOrchestratorAgy = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          gemini_dir="$HOME/.gemini/config"
          if [ -n "''${DRY_RUN:-}" ]; then
            echo "Would update $gemini_dir/mcp_config.json and $gemini_dir/import_manifest.json for local-ai-workers"
          else
            (
              ${pkgs.coreutils}/bin/mkdir -p "$gemini_dir"
              mcp_target="$gemini_dir/mcp_config.json"
              manifest_target="$gemini_dir/import_manifest.json"
              mcp_tmp=$(${pkgs.coreutils}/bin/mktemp "$mcp_target.XXXXXX")
              manifest_tmp=$(${pkgs.coreutils}/bin/mktemp "$manifest_target.XXXXXX")
              trap '${pkgs.coreutils}/bin/rm -f "$mcp_tmp" "$manifest_tmp"' EXIT

              existing_mcp='{}'
              if [ -s "$mcp_target" ]; then
                existing_mcp=$(< "$mcp_target")
              fi
              ${pkgs.jq}/bin/jq -n --argjson existing "$existing_mcp" \
                --arg cmd "${builtPackages.local-ai-mcp}/bin/local-ai-mcp" \
                --argjson timeout ${toString effectiveMcpClientTimeout} \
                '$existing | .mcpServers = ((.mcpServers // {}) + {
                  "local-ai-workers": { command: $cmd, args: [], timeoutSeconds: $timeout }
                })' > "$mcp_tmp"
              ${pkgs.coreutils}/bin/chmod 644 "$mcp_tmp"
              if ! ${pkgs.diffutils}/bin/cmp -s "$mcp_tmp" "$mcp_target"; then
                ${pkgs.coreutils}/bin/mv "$mcp_tmp" "$mcp_target"
              fi

              existing_manifest='{"imports":[]}'
              if [ -s "$manifest_target" ]; then
                existing_manifest=$(< "$manifest_target")
              fi
              now_utc=$(${pkgs.coreutils}/bin/date -u '+%Y-%m-%dT%H:%M:%SZ')
              ${pkgs.jq}/bin/jq -n --argjson existing "$existing_manifest" --arg now "$now_utc" \
                --argjson components ${lib.escapeShellArg pluginComponentsJson} \
                '($existing.imports // []) as $imports
                 | ([$imports[] | select(.name == "local-ai-orchestrator") | .importedAt][0] // $now) as $ts
                 | $existing | .imports = (
                     [$imports[] | select(.name != "local-ai-orchestrator")] + [{
                       name: "local-ai-orchestrator",
                       source: "local-ai-orchestrator",
                       importedAt: $ts,
                       components: $components
                     }]
                   )' > "$manifest_tmp"
              ${pkgs.coreutils}/bin/chmod 644 "$manifest_tmp"
              if ! ${pkgs.diffutils}/bin/cmp -s "$manifest_tmp" "$manifest_target"; then
                ${pkgs.coreutils}/bin/mv "$manifest_tmp" "$manifest_target"
              fi
            )
          fi
        '';
      })

      (lib.mkIf (cfg.configureAgy && cfg.installGlobalRules) {
        home.file.".gemini/config/plugins/local-ai-orchestrator/rules/AGENTS.md".source =
          "${repoRoot}/rules/AGENTS.md";
      })

      (lib.mkIf cfg.configurePi {
        home.file.".agents/skills/pi-read-only-scout/SKILL.md".source =
          "${repoRoot}/skills/pi-read-only-scout/SKILL.md";

        home.activation.localAiOrchestratorPi = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
          target="''${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/models.json"
          if [ -n "''${DRY_RUN:-}" ]; then
            echo "Would merge local-ai-orchestrator providers into $target"
          else
            (
              ${pkgs.coreutils}/bin/mkdir -p "$(${pkgs.coreutils}/bin/dirname "$target")"
              umask 077
              existing='{}'
              if [ -s "$target" ]; then
                existing=$(< "$target")
              fi
              tmp=$(${pkgs.coreutils}/bin/mktemp "$target.XXXXXX")
              trap '${pkgs.coreutils}/bin/rm -f "$tmp"' EXIT
              ${pkgs.jq}/bin/jq -n --argjson existing "$existing" \
                --slurpfile providers ${piProvidersJson} \
                '$existing | .providers = ((.providers // {}) * $providers[0])' > "$tmp"
              if ! ${pkgs.diffutils}/bin/cmp -s "$tmp" "$target"; then
                ${pkgs.coreutils}/bin/mv "$tmp" "$target"
              fi
            )
          fi
        '';
      })
    ]
  );
}
