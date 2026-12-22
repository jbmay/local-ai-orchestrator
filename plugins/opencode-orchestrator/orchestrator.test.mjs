import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import OrchestratorPlugin, {
  CONTROL_SENTINEL,
  HANDOFF_EXECUTE_SENTINEL,
  HANDOFF_PLAN_SENTINEL,
  formatModelSpec,
  parseModelSpec,
  parseOrchestrateArgs,
  setupOrchestrator,
} from "./orchestrator.js";

function makeMockCtx() {
  const tools = new Map();
  const commands = new Map();
  const toolHooks = new Map();
  const sessionHooks = new Map();
  const switchAgentCalls = [];
  const switchModelCalls = [];
  const promptCalls = [];
  const syntheticCalls = [];
  const interruptCalls = [];
  const eventListeners = [];

  const ctx = {
    tool: {
      async transform(fn) {
        fn({
          add(def) {
            tools.set(def.name, def);
          },
        });
        return { dispose() {} };
      },
      async hook(name, fn) {
        toolHooks.set(name, fn);
        return { dispose() {} };
      },
    },
    command: {
      async transform(fn) {
        fn({
          add(def) {
            commands.set(def.name, def);
          },
        });
        return { dispose() {} };
      },
    },
    session: {
      async hook(name, fn) {
        sessionHooks.set(name, fn);
        return { dispose() {} };
      },
      async switchAgent(payload) {
        switchAgentCalls.push(payload);
      },
      async switchModel(payload) {
        switchModelCalls.push(payload);
      },
      async prompt(payload) {
        promptCalls.push(payload);
        const promptHook = sessionHooks.get("prompt");
        if (promptHook) {
          await promptHook({
            sessionID: payload.sessionID,
            prompt: { text: payload.text },
          });
        }
      },
      async synthetic(payload) {
        syntheticCalls.push(payload);
      },
      async interrupt(payload) {
        interruptCalls.push(payload);
        return { interrupted: true };
      },
    },
    event: {
      subscribe({ signal } = {}) {
        const queue = [];
        let resolver = null;
        let closed = false;

        const push = (ev) => {
          if (closed) return;
          if (resolver) {
            const r = resolver;
            resolver = null;
            r({ value: ev, done: false });
          } else {
            queue.push(ev);
          }
        };

        const close = () => {
          closed = true;
          if (resolver) {
            const r = resolver;
            resolver = null;
            r({ value: undefined, done: true });
          }
        };

        if (signal) {
          if (signal.aborted) close();
          else signal.addEventListener("abort", close, { once: true });
        }

        eventListeners.push({ push, close });

        return {
          [Symbol.asyncIterator]() {
            return {
              next() {
                if (queue.length > 0) {
                  return Promise.resolve({ value: queue.shift(), done: false });
                }
                if (closed) {
                  return Promise.resolve({ value: undefined, done: true });
                }
                return new Promise((resolve) => {
                  resolver = resolve;
                });
              },
            };
          },
        };
      },
    },
  };

  return {
    ctx,
    tools,
    commands,
    toolHooks,
    sessionHooks,
    switchAgentCalls,
    switchModelCalls,
    promptCalls,
    syntheticCalls,
    interruptCalls,
    emitEvent(ev) {
      for (const l of eventListeners) l.push(ev);
    },
  };
}

async function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "oc-orch-test-"));
  try {
    return await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

async function flushAsync() {
  await new Promise((r) => setTimeout(r, 15));
}

test("default export conforms to OpenCode 2.5.1 v2 plugin definition", () => {
  assert.equal(typeof OrchestratorPlugin, "object");
  assert.equal(OrchestratorPlugin.id, "opencode.orchestrator");
  assert.equal(typeof OrchestratorPlugin.setup, "function");
});

test("parseModelSpec and formatModelSpec handle variants and Model.Ref shape", () => {
  const spec = parseModelSpec("primary/planner-model#medium");
  assert.deepEqual(spec, {
    providerID: "primary",
    id: "planner-model",
    variant: "medium",
  });
  assert.equal(formatModelSpec(spec), "primary/planner-model#medium");

  // Backward-compatible object input using modelID
  const fromLegacy = parseModelSpec({
    providerID: "gpu-box",
    modelID: "coder-model",
  });
  assert.deepEqual(fromLegacy, {
    providerID: "gpu-box",
    id: "coder-model",
  });
  assert.equal(
    formatModelSpec(fromLegacy),
    "gpu-box/coder-model",
  );

  assert.equal(parseModelSpec("invalid-no-slash"), null);
  assert.equal(parseModelSpec(""), null);
});

test("parseOrchestrateArgs parses all subcommands and flags", () => {
  assert.deepEqual(parseOrchestrateArgs(""), { action: "status" });
  assert.deepEqual(parseOrchestrateArgs("on"), { action: "on" });
  assert.deepEqual(parseOrchestrateArgs("off"), { action: "off" });
  assert.deepEqual(parseOrchestrateArgs("swap"), { action: "swap" });
  assert.deepEqual(parseOrchestrateArgs("review off"), {
    action: "review",
    value: false,
  });
  assert.deepEqual(parseOrchestrateArgs("review on"), {
    action: "review",
    value: true,
  });
  assert.deepEqual(parseOrchestrateArgs("checkpoint 10"), {
    action: "checkpoint",
    value: 10,
  });
  assert.deepEqual(parseOrchestrateArgs("checkpoint off"), {
    action: "checkpoint",
    value: 0,
  });
  assert.equal(parseOrchestrateArgs("checkpoint -1").action, "error");
  assert.equal(parseOrchestrateArgs("checkpoint abc").action, "error");

  const cfg = parseOrchestrateArgs(
    "primary/planner-model#medium gpu-box/coder-model#high --save --no-review",
  );
  assert.equal(cfg.action, "configure");
  assert.equal(cfg.save, true);
  assert.equal(cfg.autoReview, false);
  assert.equal(formatModelSpec(cfg.planner), "primary/planner-model#medium");
  assert.equal(
    formatModelSpec(cfg.executor),
    "gpu-box/coder-model#high",
  );

  const err = parseOrchestrateArgs("only-one-arg");
  assert.equal(err.action, "error");
});

test("depth >= 2 bypasses plugin registration completely", async () => {
  const mock = makeMockCtx();
  const dispose = await setupOrchestrator(mock.ctx, {
    env: { LOCAL_AI_ORCHESTRATOR_DEPTH: "2" },
  });
  assert.equal(mock.tools.size, 0);
  assert.equal(mock.commands.size, 0);
  assert.equal(mock.toolHooks.size, 0);
  assert.equal(mock.sessionHooks.size, 0);
  await dispose();
});

test("tool schemas implement Standard JSON Schema v1", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      for (const name of [
        "exit_plan_mode",
        "enter_plan_mode",
        "orchestrator_status",
      ]) {
        const def = mock.tools.get(name);
        assert.ok(def, `Missing tool ${name}`);
        assert.equal(def.options.codemode, false);
        assert.equal(def.input["~standard"].version, 1);
        assert.equal(def.output["~standard"].version, 1);
        const jsonSchema = def.input["~standard"].jsonSchema.input({
          target: "draft-2020-12",
        });
        assert.equal(jsonSchema.type, "object");
      }
      const bad = mock.tools
        .get("exit_plan_mode")
        .input["~standard"].validate({ wrong: 123 });
      assert.ok(Array.isArray(bad.issues) && bad.issues.length > 0);
      const good = mock.tools
        .get("exit_plan_mode")
        .input["~standard"].validate({ plan: "do work" });
      assert.deepEqual(good.value, { plan: "do work" });
    } finally {
      await dispose();
    }
  });
});

test("interactive plan-execute flow, read-only guard, and auto-review", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });

    try {
      // Disabled by default -> ordinary session untouched.
      await mock.sessionHooks.get("prompt")({
        sessionID: "s-normal",
        prompt: { text: "hello" },
      });
      assert.equal(mock.switchAgentCalls.length, 0);
      assert.equal(mock.switchModelCalls.length, 0);

      // Configure via /orchestrate command
      await mock.commands.get("orchestrate").execute({
        sessionID: "s1",
        prompt: {
          text: "primary/planner-model#medium gpu-box/coder-model#high --save",
        },
      });
      assert.ok(fs.existsSync(path.join(tmp, "orchestrator.json")));
      assert.equal(mock.syntheticCalls.length, 1);
      assert.ok(mock.syntheticCalls[0].text.includes("Configured orchestrator."));
      assert.equal(mock.syntheticCalls[0].description, mock.syntheticCalls[0].text);
      assert.equal(mock.syntheticCalls[0].resume, false);
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "primary",
        id: "planner-model",
        variant: "medium",
      });

      // Control sentinel ignored by prompt hook
      const beforeCtrl = mock.switchAgentCalls.length;
      await mock.sessionHooks.get("prompt")({
        sessionID: "s1",
        prompt: { text: `${CONTROL_SENTINEL}\nstatus` },
      });
      assert.equal(mock.switchAgentCalls.length, beforeCtrl);

      // Real user message routes to planner
      await mock.sessionHooks.get("prompt")({
        sessionID: "s1",
        prompt: { text: "Build feature X" },
      });
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");

      // Context hook injects PLAN instructions
      const ctxPlan = {
        sessionID: "s1",
        system: [{ text: "Base system prompt" }],
      };
      await mock.sessionHooks.get("context")(ctxPlan);
      assert.ok(ctxPlan.system[0].text.includes("PLAN Phase"));

      // Read-only guard blocks edit/write/patch/enter_plan_mode during plan
      for (const blocked of ["edit", "write", "patch", "enter_plan_mode"]) {
        await assert.rejects(
          () =>
            mock.toolHooks.get("execute.before")({
              sessionID: "s1",
              tool: blocked,
            }),
          /blocked during the Planner/,
        );
      }

      // Planner calls exit_plan_mode
      const exitRes = await mock.tools.get("exit_plan_mode").execute(
        { plan: "1. Edit foo.js\n2. Run tests" },
        { sessionID: "s1" },
      );
      assert.equal(exitRes.output.ok, true);
      assert.ok(exitRes.content.includes("Plan approved"));

      // Pending handoff keeps phase="plan" and blocks further tool calls until turn ends
      for (const blocked of ["write", "shell", "exit_plan_mode"]) {
        await assert.rejects(
          () =>
            mock.toolHooks.get("execute.before")({
              sessionID: "s1",
              tool: blocked,
            }),
          /already queued/i,
        );
      }
      const pendingStatus = await mock.tools
        .get("orchestrator_status")
        .execute({}, { sessionID: "s1" });
      assert.equal(pendingStatus.output.phase, "plan");
      assert.equal(pendingStatus.output.pendingHandoff, "execute");

      // session.execution.succeeded dispatches Executor prompt with switchAgent + switchModel
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s1" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 1);
      assert.equal(mock.switchAgentCalls.at(-1).agent, "build");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "gpu-box",
        id: "coder-model",
        variant: "high",
      });
      assert.ok(mock.promptCalls[0].text.includes(HANDOFF_EXECUTE_SENTINEL));

      // Execute phase allows write, blocks exit_plan_mode, and clears pendingHandoff
      await mock.toolHooks.get("execute.before")({
        sessionID: "s1",
        tool: "write",
      });
      await assert.rejects(
        () =>
          mock.toolHooks.get("execute.before")({
            sessionID: "s1",
            tool: "exit_plan_mode",
          }),
        /blocked during the Executor/,
      );
      const execStatus = await mock.tools
        .get("orchestrator_status")
        .execute({}, { sessionID: "s1" });
      assert.equal(execStatus.output.phase, "execute");
      assert.equal(execStatus.output.pendingHandoff, null);

      // Executor finishes without calling enter_plan_mode -> auto-review sends back to Planner
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s1" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 2);
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "primary",
        id: "planner-model",
        variant: "medium",
      });
      assert.ok(mock.promptCalls[1].text.includes(HANDOFF_PLAN_SENTINEL));

      // Another succeeded event in plan phase does NOT loop
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s1" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 2);
    } finally {
      await dispose();
    }
  });
});

test("explicit enter_plan_mode queues handoff and blocks tools until turn ends", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "step 1" }, { sessionID: "s-explicit" });
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-explicit" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 1);

      const backRes = await mock.tools
        .get("enter_plan_mode")
        .execute(
          { reason: "ready for review", summary: "edited file" },
          { sessionID: "s-explicit" },
        );
      assert.equal(backRes.output.ok, true);

      // Tool calls blocked until turn ends
      await assert.rejects(
        () =>
          mock.toolHooks.get("execute.before")({
            sessionID: "s-explicit",
            tool: "write",
          }),
        /already queued/i,
      );
      const dupRes = await mock.tools
        .get("enter_plan_mode")
        .execute({ reason: "duplicate" }, { sessionID: "s-explicit" });
      assert.equal(dupRes.output.ok, false);
      assert.ok(dupRes.content.includes("already queued"));

      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-explicit" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 2);
      assert.ok(mock.promptCalls[1].text.includes(HANDOFF_PLAN_SENTINEL));
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");

      // Subsequent succeeded event in plan phase does not double-fire auto-review
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-explicit" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 2);
    } finally {
      await dispose();
    }
  });
});

test("maxHandoffs = 0 (default) allows unlimited handoffs", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      for (let i = 0; i < 14; i++) {
        const res = await mock.tools
          .get(i % 2 === 0 ? "exit_plan_mode" : "enter_plan_mode")
          .execute(
            i % 2 === 0 ? { plan: `step ${i}` } : { reason: `review ${i}` },
            { sessionID: "s-unlim" },
          );
        assert.equal(res.output.ok, true);
        mock.emitEvent({
          type: "session.execution.succeeded",
          data: { sessionID: "s-unlim" },
        });
        await flushAsync();
      }
      const status = await mock.tools
        .get("orchestrator_status")
        .execute({}, { sessionID: "s-unlim" });
      assert.equal(status.output.maxHandoffs, 0);
      assert.equal(status.output.handoffs, 14);
    } finally {
      await dispose();
    }
  });
});

test("maxHandoffs circuit breaker stops handoffs", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_MAX_HANDOFFS: "2",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      const r1 = await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "step 1" }, { sessionID: "s-cap" });
      assert.ok(r1.content.includes("1/2"));
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-cap" },
      });
      await flushAsync();

      const r2 = await mock.tools
        .get("enter_plan_mode")
        .execute({ reason: "review 1" }, { sessionID: "s-cap" });
      assert.ok(r2.content.includes("2/2"));
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-cap" },
      });
      await flushAsync();

      const r3 = await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "step 2" }, { sessionID: "s-cap" });
      assert.equal(r3.output.ok, false);
      assert.ok(r3.content.includes("Handoff limit reached (2/2)"));
    } finally {
      await dispose();
    }
  });
});

test("context hook keeps system prompt byte-identical across phases, handoffs, and model swaps (KV cache stability)", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    async function captureSystemPrompt() {
      const ev = {
        sessionID: "s-cache",
        system: [{ text: "Base system prompt" }],
      };
      await mock.sessionHooks.get("context")(ev);
      return ev.system[0].text;
    }
    try {
      // 1. Initial plan phase (handoffs = 0)
      await mock.sessionHooks.get("prompt")({
        sessionID: "s-cache",
        prompt: { text: "Start task" },
      });
      const s0 = await captureSystemPrompt();

      // 2. Immediately after exit_plan_mode (handoffs = 1, pendingHandoff = execute)
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "do step 1" }, { sessionID: "s-cache" });
      const s1 = await captureSystemPrompt();

      // 3. During execute phase (handoffs = 1)
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-cache" },
      });
      await flushAsync();
      const s2 = await captureSystemPrompt();
      assert.ok(mock.promptCalls[0].text.includes("[Phase: EXECUTE | Handoff 1]"));

      // 4. Immediately after enter_plan_mode (handoffs = 2, pendingHandoff = plan)
      await mock.tools
        .get("enter_plan_mode")
        .execute({ reason: "check work" }, { sessionID: "s-cache" });
      const s3 = await captureSystemPrompt();

      // 5. During plan review phase (handoffs = 2)
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-cache" },
      });
      await flushAsync();
      const s4 = await captureSystemPrompt();
      assert.ok(
        mock.promptCalls[1].text.includes("[Phase: PLAN (Review) | Handoff 2]"),
      );

      // 6. After /orchestrate swap
      await mock.commands.get("orchestrate").execute({
        sessionID: "s-cache",
        prompt: { text: "swap" },
      });
      const s5 = await captureSystemPrompt();

      for (const [idx, snap] of [s1, s2, s3, s4, s5].entries()) {
        assert.equal(
          snap,
          s0,
          `System prompt mutated at checkpoint ${idx + 2}, which would bust KV cache`,
        );
      }
    } finally {
      await dispose();
    }
  });
});

test("deterministic interrupt handoff, user Escape safety, and scheduled checkpoint", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS: "2",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      // 1. exit_plan_mode + session.step.ended (tool-calls) interrupts immediately and dispatches executor
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Build feature" }, { sessionID: "s-det" });
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 1);
      assert.deepEqual(mock.interruptCalls[0], {
        sessionID: "s-det",
        resume: false,
      });

      mock.emitEvent({
        type: "session.execution.interrupted",
        data: { sessionID: "s-det", reason: "user" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 1);
      assert.equal(mock.switchAgentCalls.at(-1).agent, "build");
      assert.ok(mock.promptCalls[0].text.includes("[Phase: EXECUTE | Handoff 1]"));

      // 2. Scheduled review checkpoint triggers after 2 tool-call executor steps
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 1);

      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 2);

      mock.emitEvent({
        type: "session.execution.interrupted",
        data: { sessionID: "s-det", reason: "user" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 2);
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.ok(
        mock.promptCalls[1].text.includes("[Phase: PLAN (Scheduled Review) | Handoff 2]"),
      );

      // 3. Re-enter execute phase, reach step 2 with finish="stop" -> NO interrupt, normal auto-review runs
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Finish up" }, { sessionID: "s-det" });
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      mock.emitEvent({
        type: "session.execution.interrupted",
        data: { sessionID: "s-det", reason: "user" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 3);
      assert.equal(mock.promptCalls.length, 3);

      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "stop" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 3);
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-det" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 4);
      assert.ok(mock.promptCalls[3].text.includes("[Phase: PLAN (Auto-Review)"));

      // 4. User Escape (external interrupt with no pluginInterruptPending) does NOT dispatch or auto-review
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Long work" }, { sessionID: "s-det" });
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-det", finish: "tool-calls" },
      });
      await flushAsync();
      mock.emitEvent({
        type: "session.execution.interrupted",
        data: { sessionID: "s-det", reason: "user" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 5);

      mock.emitEvent({
        type: "session.execution.interrupted",
        data: { sessionID: "s-det", reason: "user" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 5);
    } finally {
      await dispose();
    }
  });
});

test("external handoff mode interrupts on handoff and scheduled checkpoint", async () => {
  await withTempDir(async (tmp) => {
    const handoffFile = path.join(tmp, "handoff.json");
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_HANDOFF_MODE: "external",
        OPENCODE_ORCHESTRATOR_HANDOFF_FILE: handoffFile,
        OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS: "2",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Implement module" }, { sessionID: "s-ext-det" });
      mock.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-ext-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mock.interruptCalls.length, 1);
      assert.deepEqual(mock.interruptCalls[0], {
        sessionID: "s-ext-det",
        resume: false,
      });
    } finally {
      await dispose();
    }

    const mockExec = makeMockCtx();
    const disposeExec = await setupOrchestrator(mockExec.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_HANDOFF_MODE: "external",
        OPENCODE_ORCHESTRATOR_HANDOFF_FILE: handoffFile,
        OPENCODE_ORCHESTRATOR_PHASE: "execute",
        OPENCODE_ORCHESTRATOR_MAX_EXECUTOR_STEPS: "2",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      await mockExec.sessionHooks.get("prompt")({
        sessionID: "s-ext-det",
        prompt: { text: "Execute plan" },
      });
      mockExec.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-ext-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mockExec.interruptCalls.length, 0);
      mockExec.emitEvent({
        type: "session.step.ended",
        data: { sessionID: "s-ext-det", finish: "tool-calls" },
      });
      await flushAsync();
      assert.equal(mockExec.interruptCalls.length, 1);
      const payload = JSON.parse(fs.readFileSync(handoffFile, "utf8"));
      assert.equal(payload.action, "plan");
      assert.ok(payload.reason.includes("Scheduled review checkpoint after 2 executor steps"));
    } finally {
      await disposeExec();
    }
  });
});

test("compaction hook injects roadmap-preservation guard only when orchestrator is enabled", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      // Disabled session untouched
      const evOff = {
        sessionID: "s-off",
        system: [{ text: "Compaction prompt" }],
      };
      await mock.sessionHooks.get("compaction")(evOff);
      assert.equal(evOff.system[0].text, "Compaction prompt");

      // Enabled session receives roadmap-preservation guard
      await mock.commands.get("orchestrate").execute({
        sessionID: "s-on",
        prompt: { text: "on" },
      });
      const evOn = {
        sessionID: "s-on",
        system: [{ text: "Compaction prompt" }],
      };
      await mock.sessionHooks.get("compaction")(evOn);
      assert.ok(
        evOn.system[0].text.includes("NEVER promote temporary per-milestone"),
      );
      assert.ok(evOn.system[0].text.includes("Completed Milestones"));

      // Normal context hook stays lean (no compaction rules injected)
      const evCtx = {
        sessionID: "s-on",
        system: [{ text: "Base system prompt" }],
      };
      await mock.sessionHooks.get("context")(evCtx);
      assert.ok(!evCtx.system[0].text.includes("Compaction Rules"));
    } finally {
      await dispose();
    }
  });
});

test("external handoff mode writes atomic JSON and skips prompt loop", async () => {
  await withTempDir(async (tmp) => {
    const handoffFile = path.join(tmp, "handoff.json");
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_HANDOFF_MODE: "external",
        OPENCODE_ORCHESTRATOR_HANDOFF_FILE: handoffFile,
        OPENCODE_ORCHESTRATOR_PLANNER: "primary/planner-model#medium",
        OPENCODE_ORCHESTRATOR_EXECUTOR:
          "gpu-box/coder-model#high",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Implement module" }, { sessionID: "s-ext" });
      assert.ok(fs.existsSync(handoffFile));
      const payload = JSON.parse(fs.readFileSync(handoffFile, "utf8"));
      assert.equal(payload.action, "execute");
      assert.equal(payload.plan, "Implement module");
      assert.equal(
        payload.targetModel,
        "gpu-box/coder-model#high",
      );
      assert.equal(payload.handoffs, 1);

      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-ext" },
      });
      await flushAsync();
      assert.equal(mock.promptCalls.length, 0);
    } finally {
      await dispose();
    }

    // Resuming in execute phase routes real message to executor
    const mockExec = makeMockCtx();
    const disposeExec = await setupOrchestrator(mockExec.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_AUTO: "1",
        OPENCODE_ORCHESTRATOR_HANDOFF_MODE: "external",
        OPENCODE_ORCHESTRATOR_HANDOFF_FILE: handoffFile,
        OPENCODE_ORCHESTRATOR_PHASE: "execute",
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      await mockExec.sessionHooks.get("prompt")({
        sessionID: "s-ext",
        prompt: { text: "Execute plan" },
      });
      assert.equal(mockExec.switchAgentCalls.at(-1).agent, "build");
      assert.equal(
        mockExec.switchModelCalls.at(-1).model.providerID,
        "gpu-box",
      );
    } finally {
      await disposeExec();
    }
  });
});

test("hardware-agnostic defaults start unconfigured and skip switchModel safely", async () => {
  await withTempDir(async (tmp) => {
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: path.join(tmp, "orchestrator.json"),
      },
    });
    try {
      const status = await mock.tools
        .get("orchestrator_status")
        .execute({}, { sessionID: "s-agnostic" });
      assert.equal(status.output.planner, "");
      assert.equal(status.output.executor, "");

      await mock.commands.get("orchestrate").execute({
        sessionID: "s-agnostic",
        prompt: { text: "status" },
      });
      assert.ok(mock.syntheticCalls.at(-1).text.includes("(unconfigured"));

      await mock.commands.get("orchestrate").execute({
        sessionID: "s-agnostic",
        prompt: { text: "on" },
      });
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.equal(mock.switchModelCalls.length, 0);
    } finally {
      await dispose();
    }
  });
});

test("install-time seeded orchestrator.json configures planner, executor, and checkpoint defaults", async () => {
  await withTempDir(async (tmp) => {
    const cfgPath = path.join(tmp, "orchestrator.json");
    fs.writeFileSync(
      cfgPath,
      JSON.stringify({
        defaultEnabled: false,
        planner: "primary/planner-model#medium",
        executor: "gpu-box/coder-model#high",
        plannerAgent: "plan",
        executorAgent: "build",
        autoReview: true,
        maxHandoffs: 0,
        maxExecutorSteps: 25,
      }),
      "utf8",
    );
    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: tmp,
      env: {
        OPENCODE_ORCHESTRATOR_STATE_FILE: path.join(tmp, "sessions.json"),
        OPENCODE_ORCHESTRATOR_CONFIG: cfgPath,
      },
    });
    try {
      await mock.commands.get("orchestrate").execute({
        sessionID: "s-seeded",
        prompt: { text: "on" },
      });
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "primary",
        id: "planner-model",
        variant: "medium",
      });

      const status = await mock.tools
        .get("orchestrator_status")
        .execute({}, { sessionID: "s-seeded" });
      assert.equal(status.output.maxExecutorSteps, 25);

      await mock.tools
        .get("exit_plan_mode")
        .execute({ plan: "Run step 1" }, { sessionID: "s-seeded" });
      mock.emitEvent({
        type: "session.execution.succeeded",
        data: { sessionID: "s-seeded" },
      });
      await flushAsync();
      assert.equal(mock.switchAgentCalls.at(-1).agent, "build");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "gpu-box",
        id: "coder-model",
        variant: "high",
      });
    } finally {
      await dispose();
    }
  });
});

test("honors XDG_CONFIG_HOME and XDG_STATE_HOME when explicit config/state overrides are unset", async () => {
  await withTempDir(async (tmp) => {
    const xdgConfig = path.join(tmp, "xdg-cfg");
    const xdgState = path.join(tmp, "xdg-state");
    const cfgDir = path.join(xdgConfig, "opencode");
    fs.mkdirSync(cfgDir, { recursive: true });
    fs.writeFileSync(
      path.join(cfgDir, "orchestrator.json"),
      JSON.stringify({
        defaultEnabled: false,
        planner: "primary/planner-model#medium",
        executor: "gpu-box/coder-model#high",
        maxExecutorSteps: 12,
      }),
      "utf8",
    );

    const mock = makeMockCtx();
    const dispose = await setupOrchestrator(mock.ctx, {
      homeDir: path.join(tmp, "unused-home"),
      env: {
        XDG_CONFIG_HOME: xdgConfig,
        XDG_STATE_HOME: xdgState,
      },
    });
    try {
      await mock.commands.get("orchestrate").execute({
        sessionID: "s-xdg",
        prompt: { text: "on" },
      });
      assert.equal(mock.switchAgentCalls.at(-1).agent, "plan");
      assert.deepEqual(mock.switchModelCalls.at(-1).model, {
        providerID: "primary",
        id: "planner-model",
        variant: "medium",
      });

      const stateFile = path.join(
        xdgState,
        "opencode-orchestrator",
        "sessions.json",
      );
      assert.equal(fs.existsSync(stateFile), true);
      const saved = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      assert.equal(saved["s-xdg"].enabled, true);
      assert.equal(saved["s-xdg"].maxExecutorSteps, 12);
    } finally {
      await dispose();
    }
  });
});
