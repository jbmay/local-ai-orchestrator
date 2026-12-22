import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const CONTROL_SENTINEL = "<!-- opencode-orchestrator:control -->";
export const HANDOFF_EXECUTE_SENTINEL =
  "<!-- opencode-orchestrator:handoff:execute -->";
export const HANDOFF_PLAN_SENTINEL =
  "<!-- opencode-orchestrator:handoff:plan -->";

const DEFAULT_CONFIG = {
  defaultEnabled: false,
  planner: null,
  executor: null,
  plannerAgent: "plan",
  executorAgent: "build",
  autoReview: true,
  maxHandoffs: 0,
  maxExecutorSteps: 15,
  handoffMode: "prompt_async",
  handoffFile: null,
};

const PLAN_BLOCKED_TOOLS = new Set([
  "edit",
  "write",
  "patch",
  "enter_plan_mode",
]);
const EXECUTE_BLOCKED_TOOLS = new Set(["exit_plan_mode"]);

/**
 * Wrap a JSON Schema object and validator in the Standard JSON Schema v1 interface
 * required by OpenCode 2.5.1 tool definitions.
 */
export function standardJsonSchema(schema, validator) {
  return {
    "~standard": {
      version: 1,
      vendor: "opencode-orchestrator",
      validate(value) {
        return validator(value);
      },
      jsonSchema: {
        input: () => ({ ...schema }),
        output: () => ({ ...schema }),
      },
    },
  };
}

function isPlainObject(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const exitPlanInputSchema = standardJsonSchema(
  {
    type: "object",
    properties: {
      plan: {
        type: "string",
        description:
          "Complete, concrete execution plan including files, steps, and verification commands.",
      },
    },
    required: ["plan"],
    additionalProperties: false,
  },
  (value) => {
    if (!isPlainObject(value)) {
      return { issues: [{ message: "Expected an object argument." }] };
    }
    if (typeof value.plan !== "string") {
      return {
        issues: [{ message: "`plan` must be a string.", path: ["plan"] }],
      };
    }
    return { value: { plan: value.plan } };
  },
);

const enterPlanInputSchema = standardJsonSchema(
  {
    type: "object",
    properties: {
      reason: {
        type: "string",
        description: "Why control is returning to the Planner model.",
      },
      summary: {
        type: "string",
        description:
          "Concise summary of edits made and verification results so far.",
      },
    },
    required: ["reason"],
    additionalProperties: false,
  },
  (value) => {
    if (!isPlainObject(value)) {
      return { issues: [{ message: "Expected an object argument." }] };
    }
    if (typeof value.reason !== "string") {
      return {
        issues: [{ message: "`reason` must be a string.", path: ["reason"] }],
      };
    }
    if (value.summary !== undefined && typeof value.summary !== "string") {
      return {
        issues: [{ message: "`summary` must be a string.", path: ["summary"] }],
      };
    }
    return {
      value:
        value.summary !== undefined
          ? { reason: value.reason, summary: value.summary }
          : { reason: value.reason },
    };
  },
);

const emptyObjectInputSchema = standardJsonSchema(
  {
    type: "object",
    properties: {},
    additionalProperties: false,
  },
  (value) => {
    if (value === undefined || value === null) return { value: {} };
    if (!isPlainObject(value)) {
      return { issues: [{ message: "Expected an object argument." }] };
    }
    return { value };
  },
);

const toolResultOutputSchema = standardJsonSchema(
  {
    type: "object",
    properties: {
      ok: { type: "boolean" },
      message: { type: "string" },
    },
    required: ["ok", "message"],
    additionalProperties: true,
  },
  (value) => {
    if (!isPlainObject(value)) {
      return { issues: [{ message: "Expected a tool output object." }] };
    }
    if (typeof value.ok !== "boolean" || typeof value.message !== "string") {
      return {
        issues: [
          { message: "Tool output must include boolean `ok` and string `message`." },
        ],
      };
    }
    return { value };
  },
);

/**
 * Parse a model spec of the form "provider/model" or "provider/model#variant"
 * (or an object with providerID + id/modelID + optional variant).
 * Returns OpenCode 2.5.1 Model.Ref shape: { providerID, id, variant? }.
 */
export function parseModelSpec(raw) {
  if (!raw) return null;
  if (typeof raw === "object") {
    const providerID = String(raw.providerID || "").trim();
    const id = String(raw.id || raw.modelID || "").trim();
    const variant = raw.variant ? String(raw.variant).trim() : undefined;
    if (!providerID || !id) return null;
    return variant ? { providerID, id, variant } : { providerID, id };
  }
  const text = String(raw).trim();
  if (!text) return null;

  let base = text;
  let variant;
  const hashIdx = text.lastIndexOf("#");
  if (hashIdx > 0) {
    base = text.slice(0, hashIdx).trim();
    variant = text.slice(hashIdx + 1).trim() || undefined;
  }

  const slashIdx = base.indexOf("/");
  if (slashIdx <= 0 || slashIdx >= base.length - 1) return null;

  const providerID = base.slice(0, slashIdx).trim();
  const id = base.slice(slashIdx + 1).trim();
  if (!providerID || !id) return null;
  return variant ? { providerID, id, variant } : { providerID, id };
}

/**
 * Format a parsed model spec object into "provider/model[#variant]".
 */
export function formatModelSpec(spec) {
  const parsed = parseModelSpec(spec);
  if (!parsed) return "";
  return parsed.variant
    ? `${parsed.providerID}/${parsed.id}#${parsed.variant}`
    : `${parsed.providerID}/${parsed.id}`;
}

/**
 * Parse arguments passed to `/orchestrate`.
 * Supports:
 * - (empty) | status
 * - on | off | swap
 * - review on | review off
 * - checkpoint <N|off>
 * - <planner> <executor> [--save] [--no-review] [--review]
 */
export function parseOrchestrateArgs(rawArgs) {
  const tokens = String(rawArgs || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);

  if (tokens.length === 0) return { action: "status" };

  const first = tokens[0].toLowerCase();
  if (first === "on" || first === "off" || first === "status" || first === "swap") {
    return { action: first };
  }

  if (first === "review") {
    const mode = (tokens[1] || "").toLowerCase();
    if (mode === "on" || mode === "off") {
      return { action: "review", value: mode === "on" };
    }
    return {
      action: "error",
      message: "Usage: /orchestrate review <on|off>",
    };
  }

  if (first === "checkpoint") {
    const raw = (tokens[1] || "").toLowerCase();
    if (raw === "off" || raw === "0") {
      return { action: "checkpoint", value: 0 };
    }
    if (/^\d+$/.test(raw)) {
      const n = Number.parseInt(raw, 10);
      if (Number.isFinite(n) && n >= 1) {
        return { action: "checkpoint", value: n };
      }
    }
    return {
      action: "error",
      message: "Usage: /orchestrate checkpoint <N|off>",
    };
  }

  let save = false;
  let autoReview;
  const positional = [];
  for (const tok of tokens) {
    if (tok === "--save") {
      save = true;
    } else if (tok === "--no-review") {
      autoReview = false;
    } else if (tok === "--review") {
      autoReview = true;
    } else if (tok.startsWith("--")) {
      return { action: "error", message: `Unknown option: ${tok}` };
    } else {
      positional.push(tok);
    }
  }

  if (positional.length === 2) {
    const planner = parseModelSpec(positional[0]);
    const executor = parseModelSpec(positional[1]);
    if (!planner) {
      return {
        action: "error",
        message: `Invalid planner model spec '${positional[0]}'. Expected provider/model[#variant].`,
      };
    }
    if (!executor) {
      return {
        action: "error",
        message: `Invalid executor model spec '${positional[1]}'. Expected provider/model[#variant].`,
      };
    }
    return {
      action: "configure",
      planner,
      executor,
      save,
      autoReview,
    };
  }

  return {
    action: "error",
    message:
      "Usage: /orchestrate [<planner> <executor> [--save] [--no-review|--review] | on | off | status | swap | review on|off | checkpoint <N|off>]",
  };
}

function parseBool(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  if (typeof value === "boolean") return value;
  const lowered = String(value).trim().toLowerCase();
  if (["1", "true", "yes", "on"].includes(lowered)) return true;
  if (["0", "false", "no", "off"].includes(lowered)) return false;
  return fallback;
}

function parsePositiveInt(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  const num = Number.parseInt(String(value), 10);
  if (!Number.isFinite(num) || num < 1) return fallback;
  return num;
}

function parseNonNegativeInt(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  const num = Number.parseInt(String(value), 10);
  if (!Number.isFinite(num) || num < 0) return fallback;
  return num;
}

function readJsonSafe(fsImpl, filePath, fallback) {
  try {
    if (!filePath || !fsImpl.existsSync(filePath)) return fallback;
    const raw = fsImpl.readFileSync(filePath, "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : fallback;
  } catch {
    return fallback;
  }
}

function writeJsonAtomic(fsImpl, filePath, data) {
  const dir = path.dirname(filePath);
  fsImpl.mkdirSync(dir, { recursive: true });
  const tmpPath = `${filePath}.tmp`;
  fsImpl.writeFileSync(tmpPath, JSON.stringify(data, null, 2), "utf8");
  fsImpl.renameSync(tmpPath, filePath);
}

function loadConfig(env, fsImpl, homeDir) {
  const xdgConfigHome = String(env.XDG_CONFIG_HOME || "").trim();
  const xdgStateHome = String(env.XDG_STATE_HOME || "").trim();
  const configBase = xdgConfigHome || path.join(homeDir, ".config");
  const stateBase = xdgStateHome || path.join(homeDir, ".local", "state");

  const configPath =
    env.OPENCODE_ORCHESTRATOR_CONFIG ||
    path.join(configBase, "opencode", "orchestrator.json");
  const fileCfg = readJsonSafe(fsImpl, configPath, {});

  const handoffModeRaw = String(
    env.OPENCODE_ORCHESTRATOR_HANDOFF_MODE ||
      fileCfg.handoffMode ||
      DEFAULT_CONFIG.handoffMode,
  )
    .trim()
    .toLowerCase();
  const handoffMode =
    handoffModeRaw === "external" ? "external" : "prompt_async";

  const phaseOverrideRaw = String(env.OPENCODE_ORCHESTRATOR_PHASE || "")
    .trim()
    .toLowerCase();
  const phaseOverride =
    phaseOverrideRaw === "plan" || phaseOverrideRaw === "execute"
      ? phaseOverrideRaw
      : null;

  const planner =
    parseModelSpec(env.OPENCODE_ORCHESTRATOR_PLANNER || fileCfg.planner) ||
    parseModelSpec(DEFAULT_CONFIG.planner);
  const executor =
    parseModelSpec(env.OPENCODE_ORCHESTRATOR_EXECUTOR || fileCfg.executor) ||
    parseModelSpec(DEFAULT_CONFIG.executor);

  return {
    configPath,
    defaultEnabled: parseBool(
      fileCfg.defaultEnabled,
      DEFAULT_CONFIG.defaultEnabled,
    ),
    autoEnable: parseBool(env.OPENCODE_ORCHESTRATOR_AUTO, false),
    planner,
    executor,
    plannerAgent: String(
      env.OPENCODE_ORCHESTRATOR_PLANNER_AGENT ||
        fileCfg.plannerAgent ||
        DEFAULT_CONFIG.plannerAgent,
    ).trim(),
    executorAgent: String(
      env.OPENCODE_ORCHESTRATOR_EXECUTOR_AGENT ||
        fileCfg.executorAgent ||
        DEFAULT_CONFIG.executorAgent,
    ).trim(),
    autoReview: parseBool(
      env.OPENCODE_ORCHESTRATOR_AUTO_REVIEW,
      parseBool(fileCfg.autoReview, DEFAULT_CONFIG.autoReview),
    ),
    maxHandoffs: parseNonNegativeInt(
      env.OPENCODE_ORCHESTRATOR_MAX_HANDOFFS,
      parseNonNegativeInt(fileCfg.maxHandoffs, DEFAULT_CONFIG.maxHandoffs),
    ),
    maxExecutorSteps: parseNonNegativeInt(
      env.OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS,
      parseNonNegativeInt(
        fileCfg.maxExecutorSteps,
        DEFAULT_CONFIG.maxExecutorSteps,
      ),
    ),
    handoffMode,
    handoffFile:
      env.OPENCODE_ORCHESTRATOR_HANDOFF_FILE ||
      fileCfg.handoffFile ||
      null,
    phaseOverride,
    stateFile:
      env.OPENCODE_ORCHESTRATOR_STATE_FILE ||
      path.join(stateBase, "opencode-orchestrator", "sessions.json"),
  };
}

function toModelRef(spec) {
  const parsed = parseModelSpec(spec);
  if (!parsed) return undefined;
  return parsed.variant
    ? { providerID: parsed.providerID, id: parsed.id, variant: parsed.variant }
    : { providerID: parsed.providerID, id: parsed.id };
}

function disposeSafely(item) {
  if (!item) return;
  try {
    if (typeof item === "function") return item();
    if (typeof item.dispose === "function") return item.dispose();
  } catch {
    // Best-effort cleanup.
  }
}

/**
 * Setup the OpenCode 2.5.1 v2 Plan-Execute Orchestrator plugin against `ctx`.
 * Dependency-injected via `deps` for deterministic unit testing.
 */
export async function setupOrchestrator(
  ctx,
  {
    env = process.env,
    fsImpl = fs,
    homeDir = os.homedir(),
    now = () => Date.now(),
  } = {},
) {
  const depth = Number.parseInt(
    String(env.LOCAL_AI_ORCHESTRATOR_DEPTH || "0"),
    10,
  );
  if (Number.isFinite(depth) && depth >= 2) {
    return () => {};
  }

  const config = loadConfig(env, fsImpl, homeDir);
  const persisted = readJsonSafe(fsImpl, config.stateFile, {});
  const sessions = new Map(Object.entries(persisted));
  const dispatching = new Set();
  const disposables = [];
  const abortController = new AbortController();

  function saveSessions() {
    try {
      const obj = Object.fromEntries(sessions.entries());
      writeJsonAtomic(fsImpl, config.stateFile, obj);
    } catch {
      // State persistence is best-effort and must never break OpenCode.
    }
  }

  function getOrCreateState(sessionID) {
    const key = sessionID || "__default__";
    let state = sessions.get(key);
    if (!state) {
      state = {
        enabled: config.defaultEnabled || config.autoEnable,
        phase: config.phaseOverride || "plan",
        planner: config.planner,
        executor: config.executor,
        autoReview: config.autoReview,
        maxHandoffs: config.maxHandoffs,
        maxExecutorSteps: config.maxExecutorSteps,
        handoffs: 0,
        executorSteps: 0,
        pendingHandoff: null,
        pendingInterrupt: false,
        pluginInterruptPending: false,
        awaitingReview: false,
        updatedAt: now(),
      };
      sessions.set(key, state);
    }
    return state;
  }

  function statusObject(state, sessionID) {
    return {
      sessionID: sessionID || "__default__",
      enabled: Boolean(state.enabled),
      phase: state.phase,
      planner: formatModelSpec(state.planner),
      executor: formatModelSpec(state.executor),
      plannerAgent: config.plannerAgent,
      executorAgent: config.executorAgent,
      autoReview: Boolean(state.autoReview),
      handoffs: state.handoffs,
      maxHandoffs: state.maxHandoffs,
      maxExecutorSteps: Number.isInteger(state.maxExecutorSteps)
        ? state.maxExecutorSteps
        : config.maxExecutorSteps,
      executorSteps: state.executorSteps || 0,
      handoffMode: config.handoffMode,
      pendingHandoff: state.pendingHandoff
        ? state.pendingHandoff.targetPhase
        : null,
    };
  }

  function isHandoffLimitReached(state) {
    return state.maxHandoffs > 0 && state.handoffs >= state.maxHandoffs;
  }

  function formatHandoffTag(state) {
    return state.maxHandoffs > 0
      ? `${state.handoffs}/${state.maxHandoffs}`
      : `${state.handoffs}`;
  }

  function formatStatusText(state, sessionID) {
    const info = statusObject(state, sessionID);
    return [
      `Plan-Execute Orchestrator: ${info.enabled ? "ON" : "OFF"}`,
      `Phase: ${info.phase}`,
      `Planner: ${info.planner || "(unconfigured — run /orchestrate <planner> <executor> --save)"} (agent: ${info.plannerAgent})`,
      `Executor: ${info.executor || "(unconfigured — run /orchestrate <planner> <executor> --save)"} (agent: ${info.executorAgent})`,
      `Auto-review: ${info.autoReview ? "on" : "off"}`,
      `Handoffs: ${info.maxHandoffs > 0 ? `${info.handoffs}/${info.maxHandoffs}` : `${info.handoffs} (unlimited)`}`,
      `Checkpoint: ${info.maxExecutorSteps > 0 ? `every ${info.maxExecutorSteps} executor steps (current: ${info.executorSteps})` : "off"}`,
      `Mode: ${info.handoffMode}`,
    ].join("\n");
  }

  function writeExternalHandoff(payload) {
    if (!config.handoffFile) {
      throw new Error(
        "OPENCODE_ORCHESTRATOR_HANDOFF_FILE must be set when handoffMode is 'external'.",
      );
    }
    writeJsonAtomic(fsImpl, config.handoffFile, payload);
  }

  async function applyRouting(sessionID, state, phase) {
    if (!sessionID || sessionID === "__default__" || !ctx?.session) return;
    const targetAgent =
      phase === "execute" ? config.executorAgent : config.plannerAgent;
    const targetModel = toModelRef(
      phase === "execute" ? state.executor : state.planner,
    );
    try {
      if (typeof ctx.session.switchAgent === "function") {
        await ctx.session.switchAgent({ sessionID, agent: targetAgent });
      }
      if (targetModel && typeof ctx.session.switchModel === "function") {
        await ctx.session.switchModel({ sessionID, model: targetModel });
      }
    } catch {
      // Missing/uninitialized session should not crash the hook.
    }
  }

  // Static protocol block injected into ev.system[0] so phase changes and handoff
  // counts never mutate the prompt prefix or invalidate KV cache on either model.
  const ORCHESTRATOR_SYSTEM_PROTOCOL = [
    "## Plan-Execute Orchestrator Protocol",
    "This session alternates between a read-only Planner (`plan` agent) and an Executor (`build` agent) within one shared conversation. Follow the rules for whichever phase is currently active (indicated by the most recent agent/handoff message in the conversation; every new user request starts in PLAN Phase):",
    "- **PLAN Phase (Read-Only):** `edit`, `write`, `patch`, and `enter_plan_mode` are blocked. Inspect the codebase, resolve design decisions, and write a concrete implementation and verification plan. Call `exit_plan_mode({ plan })` once ready to switch to the Executor model, then stop calling tools and end your turn immediately so the handoff takes effect. When reviewing completed Executor work, verify diffs/tests and either call `exit_plan_mode` with targeted fixes or present the final summary directly without calling `exit_plan_mode`.",
    "- **EXECUTE Phase:** Follow the approved plan thoroughly, edit files, and run verification commands. Do NOT call `exit_plan_mode` during execution. Call `enter_plan_mode({ reason, summary })` if you hit a blocker, need a design decision, or finish a major milestone needing Planner review, then stop calling tools and end your turn immediately. If you finish without calling `enter_plan_mode`, control automatically returns to the Planner for review.",
  ].join("\n");

  const ORCHESTRATOR_COMPACTION_GUARD = [
    "## Plan-Execute Orchestrator Compaction Rules",
    "- **Preserve the full end-to-end roadmap objective** (all requested milestones/phases from the original prompt or spec file) under `## Objective` and `## Requirements`.",
    '- **NEVER promote temporary per-milestone or per-handoff Executor scope guards** (such as "Do NOT start Milestone N+1", "return to Planner after M2", or "stop after this step") into global `## Requirements` or session-wide constraints.',
    "- Clearly separate **Completed Milestones**, **Remaining Milestones**, and **Current Step Scope**, so the Planner continues through all remaining milestones after compaction instead of stopping early.",
    "- Preserve exact milestone numbers and titles from the original specification without renumbering or swapping them.",
  ].join("\n");

  async function reportCommandStatus(sessionID, reply) {
    if (!sessionID || sessionID === "__default__" || !ctx?.session) return;
    if (typeof ctx.session.synthetic === "function") {
      await ctx.session.synthetic({
        sessionID,
        text: reply,
        description: reply,
        resume: false,
      });
      return;
    }
    if (typeof ctx.session.prompt === "function") {
      await ctx.session.prompt({
        sessionID,
        text: `${CONTROL_SENTINEL}\n${reply}`,
        resume: false,
      });
    }
  }

  async function triggerPluginInterrupt(sessionID, state) {
    state.pendingInterrupt = false;
    if (
      !sessionID ||
      sessionID === "__default__" ||
      typeof ctx?.session?.interrupt !== "function"
    ) {
      saveSessions();
      return false;
    }
    state.pluginInterruptPending = true;
    state.updatedAt = now();
    saveSessions();
    try {
      const res = await ctx.session.interrupt({ sessionID, resume: false });
      if (res && res.interrupted === false) {
        state.pluginInterruptPending = false;
        saveSessions();
        return false;
      }
      return true;
    } catch {
      state.pluginInterruptPending = false;
      saveSessions();
      return false;
    }
  }

  async function handleStepEnded(sessionID, evData) {
    if (!sessionID) return;
    const state = sessions.get(sessionID);
    if (!state || !state.enabled) return;

    const finish = evData?.finish;

    // 1. Explicit handoff queued by exit_plan_mode / enter_plan_mode
    if (state.pendingInterrupt) {
      if (finish === "stop") {
        state.pendingInterrupt = false;
        state.updatedAt = now();
        saveSessions();
        return;
      }
      await triggerPluginInterrupt(sessionID, state);
      return;
    }

    // 2. Deterministic scheduled review checkpoint during EXECUTE phase
    if (state.phase === "execute" && !state.pendingHandoff) {
      state.executorSteps = (state.executorSteps || 0) + 1;
      state.updatedAt = now();

      // If the Executor already finished naturally on this step, let auto-review handle it.
      if (finish === "stop") {
        saveSessions();
        return;
      }

      const limit = Number.isInteger(state.maxExecutorSteps)
        ? state.maxExecutorSteps
        : config.maxExecutorSteps;

      if (
        limit > 0 &&
        state.executorSteps >= limit &&
        !isHandoffLimitReached(state)
      ) {
        const stepCount = state.executorSteps;
        state.executorSteps = 0;
        state.handoffs += 1;
        state.awaitingReview = false;
        const reason = `Scheduled review checkpoint after ${stepCount} executor steps`;

        if (config.handoffMode === "external") {
          state.phase = "plan";
          state.pendingHandoff = null;
          writeExternalHandoff({
            action: "plan",
            reason,
            summary: "",
            targetAgent: config.plannerAgent,
            targetModel: formatModelSpec(state.planner),
            handoffs: state.handoffs,
            maxHandoffs: state.maxHandoffs,
            sessionID,
            ts: state.updatedAt,
          });
          saveSessions();
          await triggerPluginInterrupt(sessionID, state);
          return;
        }

        state.pendingHandoff = {
          targetPhase: "plan",
          text: `${HANDOFF_PLAN_SENTINEL}\n[Phase: PLAN (Scheduled Review) | Handoff ${formatHandoffTag(state)}]\n\n${reason}.\n\nInspect the repository state, diffs, and test results. Either call \`exit_plan_mode\` with remaining work or targeted fixes, or present the final summary to the user.`,
        };
        saveSessions();
        await triggerPluginInterrupt(sessionID, state);
        return;
      }

      saveSessions();
    }
  }

  async function handleExecutionEnded(sessionID, { interrupted = false } = {}) {
    if (!sessionID || dispatching.has(sessionID)) return;
    const state = sessions.get(sessionID);
    if (!state || !state.enabled) return;

    if (interrupted) {
      if (!state.pluginInterruptPending) {
        // User Escape / external abort: do not dispatch or auto-review.
        state.pendingInterrupt = false;
        state.awaitingReview = false;
        state.updatedAt = now();
        saveSessions();
        return;
      }
      state.pluginInterruptPending = false;
      state.pendingInterrupt = false;
    } else {
      state.pluginInterruptPending = false;
      state.pendingInterrupt = false;
    }

    if (typeof ctx?.session?.prompt !== "function") {
      saveSessions();
      return;
    }

    let targetPhase;
    let dispatchText;

    if (state.pendingHandoff) {
      const pending = state.pendingHandoff;
      state.pendingHandoff = null;
      state.executorSteps = 0;
      if (pending.targetPhase === "execute") {
        state.phase = "execute";
        state.awaitingReview = true;
        targetPhase = "execute";
      } else {
        state.phase = "plan";
        state.awaitingReview = false;
        targetPhase = "plan";
      }
      dispatchText = pending.text;
      state.updatedAt = now();
      saveSessions();
    } else if (
      !interrupted &&
      state.phase === "execute" &&
      state.autoReview &&
      state.awaitingReview &&
      !isHandoffLimitReached(state)
    ) {
      state.awaitingReview = false;
      state.executorSteps = 0;
      state.handoffs += 1;
      state.phase = "plan";
      targetPhase = "plan";
      state.updatedAt = now();
      saveSessions();
      dispatchText = `${HANDOFF_PLAN_SENTINEL}\n[Phase: PLAN (Auto-Review) | Handoff ${formatHandoffTag(state)}]\n\nThe Executor turn finished without explicitly handing back. Review the repository state, diffs, and test results. Either call \`exit_plan_mode\` with targeted fixes or present the final summary to the user.`;
    } else {
      saveSessions();
      return;
    }

    dispatching.add(sessionID);
    try {
      await applyRouting(sessionID, state, targetPhase);
      await ctx.session.prompt({
        sessionID,
        text: dispatchText,
      });
    } finally {
      dispatching.delete(sessionID);
    }
  }

  // 1. Custom tools (exit_plan_mode, enter_plan_mode, orchestrator_status)
  if (typeof ctx?.tool?.transform === "function") {
    const d = await ctx.tool.transform((tools) => {
      tools.add({
        name: "exit_plan_mode",
        options: { codemode: false },
        description:
          "Approve the current plan and hand off execution in the same session to the Executor model.",
        input: exitPlanInputSchema,
        output: toolResultOutputSchema,
        async execute(args, toolCtx) {
          const sessionID = toolCtx?.sessionID || "__default__";
          const state = getOrCreateState(sessionID);
          if (!state.enabled) {
            const msg =
              "Plan-Execute Orchestrator is disabled for this session. Enable it with /orchestrate on.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (state.phase !== "plan") {
            const msg = "Cannot call exit_plan_mode during the execute phase.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (state.pendingHandoff) {
            const msg =
              "A handoff is already queued for when this turn ends. Stop calling tools and finish your message now.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (isHandoffLimitReached(state)) {
            const msg = `Handoff limit reached (${formatHandoffTag(state)}). Stopping without switching to executor; summarize status for the user.`;
            return { output: { ok: false, message: msg }, content: msg };
          }

          const planText = String(args?.plan || "").trim();
          if (!planText) {
            const msg = "Provide a non-empty plan when calling exit_plan_mode.";
            return { output: { ok: false, message: msg }, content: msg };
          }

          state.handoffs += 1;
          state.executorSteps = 0;
          state.awaitingReview = false;
          state.pendingInterrupt = true;
          state.updatedAt = now();

          if (config.handoffMode === "external") {
            state.phase = "execute";
            state.pendingHandoff = null;
            writeExternalHandoff({
              action: "execute",
              plan: planText,
              targetAgent: config.executorAgent,
              targetModel: formatModelSpec(state.executor),
              handoffs: state.handoffs,
              maxHandoffs: state.maxHandoffs,
              sessionID,
              ts: state.updatedAt,
            });
            saveSessions();
            const msg = `Plan approved (handoff ${formatHandoffTag(state)}). External handoff written for Executor (${formatModelSpec(state.executor) || "current model"}). End this turn now.`;
            return { output: { ok: true, message: msg }, content: msg };
          }

          state.pendingHandoff = {
            targetPhase: "execute",
            text: `${HANDOFF_EXECUTE_SENTINEL}\n[Phase: EXECUTE | Handoff ${formatHandoffTag(state)}]\n\nExecute the following approved plan carefully. Edit files and run verification commands as needed, then call \`enter_plan_mode\` if you hit a blocker or finish a milestone needing review.\n\n${planText}`,
          };
          saveSessions();
          const msg = `Plan approved (handoff ${formatHandoffTag(state)}). Switching to Executor (${formatModelSpec(state.executor) || "current model"}) AFTER you end this turn. STOP calling tools now and reply with one short sentence confirming the handoff.`;
          return { output: { ok: true, message: msg }, content: msg };
        },
      });

      tools.add({
        name: "enter_plan_mode",
        options: { codemode: false },
        description:
          "Hand control back to the Planner model in the same session for review, a design decision, or after hitting a blocker.",
        input: enterPlanInputSchema,
        output: toolResultOutputSchema,
        async execute(args, toolCtx) {
          const sessionID = toolCtx?.sessionID || "__default__";
          const state = getOrCreateState(sessionID);
          if (!state.enabled) {
            const msg =
              "Plan-Execute Orchestrator is disabled for this session. Enable it with /orchestrate on.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (state.phase !== "execute") {
            const msg = "Cannot call enter_plan_mode during the plan phase.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (state.pendingHandoff) {
            const msg =
              "A handoff is already queued for when this turn ends. Stop calling tools and finish your message now.";
            return { output: { ok: false, message: msg }, content: msg };
          }
          if (isHandoffLimitReached(state)) {
            const msg = `Handoff limit reached (${formatHandoffTag(state)}). Stopping without switching to planner; summarize current status for the user.`;
            return { output: { ok: false, message: msg }, content: msg };
          }

          const reason =
            String(args?.reason || "").trim() || "Executor requested review.";
          const summary = args?.summary ? String(args.summary).trim() : "";

          state.handoffs += 1;
          state.executorSteps = 0;
          state.awaitingReview = false;
          state.pendingInterrupt = true;
          state.updatedAt = now();

          if (config.handoffMode === "external") {
            state.phase = "plan";
            state.pendingHandoff = null;
            writeExternalHandoff({
              action: "plan",
              reason,
              summary,
              targetAgent: config.plannerAgent,
              targetModel: formatModelSpec(state.planner),
              handoffs: state.handoffs,
              maxHandoffs: state.maxHandoffs,
              sessionID,
              ts: state.updatedAt,
            });
            saveSessions();
            const msg = `Returned control to Planner (${formatModelSpec(state.planner) || "current model"}) (handoff ${formatHandoffTag(state)}). External handoff written. End this turn now.`;
            return { output: { ok: true, message: msg }, content: msg };
          }

          const body = [
            HANDOFF_PLAN_SENTINEL,
            `[Phase: PLAN (Review) | Handoff ${formatHandoffTag(state)}]`,
            "",
            `The Executor handed control back to the Planner (${reason}).`,
            summary ? `\nSummary:\n${summary}` : "",
            "\nInspect the repository state and verification results. Either call `exit_plan_mode` with a follow-up plan or provide the final response to the user.",
          ]
            .filter((line) => line !== "")
            .join("\n");

          state.pendingHandoff = {
            targetPhase: "plan",
            text: body,
          };
          saveSessions();
          const msg = `Returning control to Planner (${formatModelSpec(state.planner) || "current model"}) (handoff ${formatHandoffTag(state)}) AFTER you end this turn. STOP calling tools now and reply with one short sentence confirming the handoff.`;
          return { output: { ok: true, message: msg }, content: msg };
        },
      });

      tools.add({
        name: "orchestrator_status",
        options: { codemode: false },
        description:
          "Inspect the current OpenCode Plan-Execute Orchestrator session state.",
        input: emptyObjectInputSchema,
        output: toolResultOutputSchema,
        async execute(_args, toolCtx) {
          const sessionID = toolCtx?.sessionID || "__default__";
          const state = getOrCreateState(sessionID);
          const info = statusObject(state, sessionID);
          const msg = JSON.stringify(info, null, 2);
          return { output: { ok: true, message: msg, ...info }, content: msg };
        },
      });
    });
    disposables.push(d);
  }

  // 2. `/orchestrate` command
  if (typeof ctx?.command?.transform === "function") {
    const d = await ctx.command.transform((cmds) => {
      cmds.add({
        name: "orchestrate",
        description:
          "Configure or control single-session Plan-Execute model switching",
        async execute(cmdCtx) {
          const sessionID = cmdCtx?.sessionID || "__default__";
          const rawArgs = cmdCtx?.prompt?.text ?? "";
          const state = getOrCreateState(sessionID);
          const parsed = parseOrchestrateArgs(rawArgs);
          let reply = "";

          if (parsed.action === "error") {
            reply = parsed.message;
          } else if (parsed.action === "status") {
            reply = formatStatusText(state, sessionID);
          } else if (parsed.action === "on") {
            state.enabled = true;
            state.phase = "plan";
            state.pendingHandoff = null;
            state.awaitingReview = false;
            state.updatedAt = now();
            saveSessions();
            if (config.handoffMode === "prompt_async") {
              await applyRouting(sessionID, state, "plan");
            }
            reply = `Enabled orchestrator for this session.\n${formatStatusText(state, sessionID)}`;
          } else if (parsed.action === "off") {
            state.enabled = false;
            state.pendingHandoff = null;
            state.awaitingReview = false;
            state.updatedAt = now();
            saveSessions();
            reply =
              "Disabled orchestrator for this session. Normal OpenCode routing restored.";
          } else if (parsed.action === "swap") {
            const prevPlanner = state.planner;
            state.planner = state.executor;
            state.executor = prevPlanner;
            state.updatedAt = now();
            saveSessions();
            if (state.enabled && config.handoffMode === "prompt_async") {
              await applyRouting(sessionID, state, state.phase);
            }
            reply = `Swapped planner and executor models.\n${formatStatusText(state, sessionID)}`;
          } else if (parsed.action === "review") {
            state.autoReview = parsed.value;
            state.updatedAt = now();
            saveSessions();
            reply = `Auto-review set to ${state.autoReview ? "on" : "off"}.`;
          } else if (parsed.action === "checkpoint") {
            state.maxExecutorSteps = parsed.value;
            if (parsed.value === 0) {
              state.executorSteps = 0;
            }
            state.updatedAt = now();
            saveSessions();
            reply =
              parsed.value > 0
                ? `Executor checkpoint set to every ${parsed.value} steps.`
                : "Executor checkpoint disabled.";
          } else if (parsed.action === "configure") {
            state.enabled = true;
            state.phase = "plan";
            state.planner = parsed.planner;
            state.executor = parsed.executor;
            if (parsed.autoReview !== undefined) {
              state.autoReview = parsed.autoReview;
            }
            state.handoffs = 0;
            state.pendingHandoff = null;
            state.awaitingReview = false;
            state.updatedAt = now();
            saveSessions();
            if (config.handoffMode === "prompt_async") {
              await applyRouting(sessionID, state, "plan");
            }

            let saveNote = "";
            if (parsed.save) {
              try {
                const existing = readJsonSafe(fsImpl, config.configPath, {});
                writeJsonAtomic(fsImpl, config.configPath, {
                  ...existing,
                  planner: formatModelSpec(state.planner),
                  executor: formatModelSpec(state.executor),
                  autoReview: state.autoReview,
                  maxExecutorSteps: Number.isInteger(state.maxExecutorSteps)
                    ? state.maxExecutorSteps
                    : config.maxExecutorSteps,
                });
                saveNote = `\nSaved defaults to ${config.configPath}.`;
              } catch (err) {
                saveNote = `\nWarning: could not save defaults to ${config.configPath} (${err?.message || err}).`;
              }
            }
            reply = `Configured orchestrator.\n${formatStatusText(state, sessionID)}${saveNote}`;
          }

          await reportCommandStatus(sessionID, reply);
        },
      });
    });
    disposables.push(d);
  }

  // 3. Tool phase guard (`tool.hook("execute.before")`)
  if (typeof ctx?.tool?.hook === "function") {
    const d = await ctx.tool.hook("execute.before", async (t) => {
      if (!t) return;
      const sessionID = t.sessionID || "__default__";
      const state = sessions.get(sessionID);
      if (!state || !state.enabled) return;

      const toolName = String(t.tool || "");
      if (state.pendingHandoff && toolName !== "orchestrator_status") {
        const nextRole =
          state.pendingHandoff.targetPhase === "execute" ? "Executor" : "Planner";
        throw new Error(
          `A handoff to the ${nextRole} is already queued for when this turn ends. Do NOT call '${toolName}' or any other tools — end your turn now so the handoff can proceed.`,
        );
      }
      if (state.phase === "plan" && PLAN_BLOCKED_TOOLS.has(toolName)) {
        throw new Error(
          `Tool '${toolName}' is blocked during the Planner (read-only) phase. Call exit_plan_mode({ plan }) to switch to the Executor model first.`,
        );
      }
      if (state.phase === "execute" && EXECUTE_BLOCKED_TOOLS.has(toolName)) {
        throw new Error(
          `Tool '${toolName}' is blocked during the Executor phase. Call enter_plan_mode({ reason, summary }) to return to the Planner model.`,
        );
      }
    });
    disposables.push(d);
  }

  // 4. Prompt routing (`session.hook("prompt")`)
  if (typeof ctx?.session?.hook === "function") {
    const promptDisp = await ctx.session.hook("prompt", async (ev) => {
      if (!ev) return;
      const sessionID = ev.sessionID || "__default__";
      const text = String(ev.prompt?.text || "");

      if (text.includes(CONTROL_SENTINEL)) {
        return;
      }

      const state = getOrCreateState(sessionID);

      if (text.includes(HANDOFF_EXECUTE_SENTINEL)) {
        state.enabled = true;
        state.phase = "execute";
        state.executorSteps = 0;
        state.pendingInterrupt = false;
        state.pluginInterruptPending = false;
        state.awaitingReview = config.handoffMode === "prompt_async";
        state.updatedAt = now();
        saveSessions();
        await applyRouting(sessionID, state, "execute");
        return;
      }

      if (text.includes(HANDOFF_PLAN_SENTINEL)) {
        state.enabled = true;
        state.phase = "plan";
        state.executorSteps = 0;
        state.pendingInterrupt = false;
        state.pluginInterruptPending = false;
        state.awaitingReview = false;
        state.updatedAt = now();
        saveSessions();
        await applyRouting(sessionID, state, "plan");
        return;
      }

      if (!state.enabled) {
        if (config.autoEnable) {
          state.enabled = true;
        } else {
          return;
        }
      }

      if (config.phaseOverride === "execute") {
        state.phase = "execute";
        state.updatedAt = now();
        saveSessions();
        await applyRouting(sessionID, state, "execute");
        return;
      }

      if (config.handoffMode !== "external") {
        state.handoffs = 0;
        state.pendingHandoff = null;
        state.awaitingReview = false;
      }
      state.executorSteps = 0;
      state.pendingInterrupt = false;
      state.pluginInterruptPending = false;
      state.phase = "plan";
      state.updatedAt = now();
      saveSessions();
      await applyRouting(sessionID, state, "plan");
    });
    disposables.push(promptDisp);

    // 5. System prompt injection (`session.hook("context")`)
    const contextDisp = await ctx.session.hook("context", async (ev) => {
      if (!ev || !Array.isArray(ev.system) || ev.system.length === 0) return;
      const sessionID = ev.sessionID || ev.session?.id || "__default__";
      const state = sessions.get(sessionID);
      if (!state || !state.enabled) return;

      const first = ev.system[0];
      if (first && typeof first.text === "string") {
        ev.system[0] = {
          ...first,
          text: `${first.text}\n\n${ORCHESTRATOR_SYSTEM_PROTOCOL}`,
        };
      }
    });
    disposables.push(contextDisp);

    // 5b. Compaction guard (`session.hook("compaction")`)
    const compactionDisp = await ctx.session.hook("compaction", async (ev) => {
      if (!ev || !Array.isArray(ev.system) || ev.system.length === 0) return;
      const sessionID = ev.sessionID || ev.session?.id || "__default__";
      const state = sessions.get(sessionID);
      if (!state || !state.enabled) return;

      const first = ev.system[0];
      if (first && typeof first.text === "string") {
        ev.system[0] = {
          ...first,
          text: `${first.text}\n\n${ORCHESTRATOR_COMPACTION_GUARD}`,
        };
      }
    });
    disposables.push(compactionDisp);
  }

  // 6. Deterministic step-end interrupt, checkpoint, and idle handoff loop (`event.subscribe`)
  if (typeof ctx?.event?.subscribe === "function") {
    const subscribedTypes =
      config.handoffMode === "prompt_async"
        ? [
            "session.step.ended",
            "session.execution.succeeded",
            "session.execution.interrupted",
          ]
        : ["session.step.ended"];
    const stream = ctx.event.subscribe({
      types: subscribedTypes,
      signal: abortController.signal,
    });
    (async () => {
      try {
        for await (const ev of stream) {
          if (abortController.signal.aborted) break;
          const sessionID = ev?.data?.sessionID;
          if (ev?.type === "session.step.ended") {
            await handleStepEnded(sessionID, ev?.data);
          } else if (
            config.handoffMode === "prompt_async" &&
            ev?.type === "session.execution.succeeded"
          ) {
            await handleExecutionEnded(sessionID, { interrupted: false });
          } else if (
            config.handoffMode === "prompt_async" &&
            ev?.type === "session.execution.interrupted"
          ) {
            await handleExecutionEnded(sessionID, { interrupted: true });
          }
        }
      } catch {
        // Subscription ended or aborted during shutdown.
      }
    })();
  }

  return async () => {
    abortController.abort();
    for (const d of disposables) {
      await disposeSafely(d);
    }
  };
}

/** OpenCode 2.5.1 v2 plugin definition. */
export const OrchestratorPlugin = {
  id: "opencode.orchestrator",
  async setup(ctx) {
    return setupOrchestrator(ctx);
  },
};

export default OrchestratorPlugin;
