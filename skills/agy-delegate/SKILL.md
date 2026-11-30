---
name: agy-delegate
description: Delegate a scoped subtask to a Gemini model through Google's authenticated agy CLI. Use when the user requests agy/Gemini delegation, for cross-component architecture tradeoffs, independent review of authentication/concurrency/stateful changes, or debugging that remains unresolved after a local first pass.
---

# Delegate to Gemini through agy

Keep Pi/OpenCode as the primary agent. Use the installed `agy-delegate` command
to run the official Google CLI as a separate worker and bring its result back
into the primary conversation. Google credentials stay in agy's own login;
do not configure a subscription-backed Gemini provider or proxy its tokens.
If you are already the agy worker, or `AGY_DELEGATE_WORKER=1` is present,
complete the delegated task directly. Do not delegate it again.

## Routing rules

- Honor an explicit request to use agy, including any named Gemini model and
  the particular part of the task the user wants delegated.
- Unless the user asks for local-only work, use one scoped delegation for
  cross-component architecture tradeoffs, an independent review of changes to
  authentication/concurrency/stateful behavior, or diagnosis still unresolved
  after a local first pass. Keep routine edits and straightforward debugging on
  your configured local worker roles, and escalate frontier planning,
  architecture, or independent review to `gemini-4-neon-high` (or
  `gemini-4-neon-xhigh`) via `agy-delegate`.
- Announce the delegated subtask and model. Automatic selection is a model
  decision; `/agy` or `/skill:agy-delegate` makes the user's intent explicit.

## Run the worker

Run from the relevant project directory. The default model is
`gemini-4-neon-high`; list the currently available slugs with
`agy-delegate --list-models`. A user can set `AGY_DELEGATE_MODEL` for a default
or pass `--model` for one task.

For a short scoped task:

```bash
agy-delegate --model gemini-4-neon-high -- 'Review src/auth.ts for session expiry bugs. Return findings with file/line references; do not edit files.'
```

For larger context, prepare a temporary prompt file with the harness's file
tool or a correctly quoted heredoc, then run:

```bash
agy-delegate --model gemini-4-neon-high --file /path/to/task-prompt.txt
```

Include the goal, selected files, relevant evidence, constraints, and requested
output. The worker has its own conversation: it does not automatically receive
the parent's history. Share the context needed for that subtask rather than
dumping the entire conversation or unrelated credentials/configuration.

The default is `--mode plan`, with an analysis-only task instruction. When the
user's request explicitly delegates implementation, use `--mode accept-edits`
and specify the exact files and edits in scope. Execution mode and prompt
instructions are not an operating-system sandbox. The wrapper retains agy's
configured permission policy and never bypasses it; headless shell tools may
be denied unless the user has already allowed them in agy.

The default timeout is ten minutes; `AGY_DELEGATE_TIMEOUT` changes it. Do not
retry indefinitely or switch to a different authenticated provider when agy
reports authentication, quota, permission, or timeout failures. Report the
failure and continue the parts that can be completed locally.

## Integrate the result

The command prints the response text. `--json` retains the official result
envelope, including conversation ID and usage. Assess findings against local
code/evidence before applying recommendations. For delegated implementation,
inspect the resulting diff and run the relevant local checks. Keep ownership of
the final answer in the primary harness, identifying which portion used agy.
