# Design Spec: JudgeGuard Reality & Coherence Hooks (`plugins/judgeguard-hooks`), NVMe + OpenWebUI LLM Routing, and CodyMaster Repair

**Date:** 2026-12-05  
**Status:** Revised Draft (Aligned with User Policy: Zero Security Bans, Full `sudo`, NVMe + OpenWebUI Local/Cloud LLM Judge, Reality & Workflow Coherence Priority)  
**Selected Approach:** Pristup C — Standalone local Antigravity plugin (`plugins/judgeguard-hooks/`) installed via `agy plugin install`, paired with `cody-master/hooks.json` repair, `superpowers` coordination, and `~/.gemini/MASTER_ORCHESTRATION.md` restoration.

---

## 1. Intent & Core Philosophy

JudgeGuard is **NOT** a security scanner, permission cop, or `sudo` blocker. The agent and JudgeGuard operate with **full `sudo` freedom and zero security restrictions (`Nema zabrana`)**.

Instead, JudgeGuard acts as an **always-on Reality, Sense, and Workflow Coherence Auditor** (`REALNOST i SMISAO`):
1. **Never skipped, never blindly approved:** Every substantive/mutating action (`PreToolUse`) and turn completion (`Stop`) is actively evaluated against the user's previous prompt (`lastUserInput`), real workspace state, and the active workflow trace (`tok rada`).
2. **Ultra-low token cost on JudgeGuard responses:**
   - Local NVMe Ollama (`qwen2.5-coder:3b`, warm latency `~0.22 s`) handles fast checks with `0` cloud API tokens.
   - Cloud `gemini-3.5-flash-lite` via OpenWebUI's local proxy (`http://127.0.0.1:8000/gemini/v1`, using keys from `/home/kizamladjanijebac/OPEN-WEB-UI-NEW/.env`) runs hybrid escalation / final `Stop` audit with strict output token caps (`max_tokens: 40`, compact JSON `{"ok":1}` or `{"ok":0,"why":"..."}`).
   - Approved actions inject **0 tokens** into the main agent's conversation.
3. **NVMe-backed infrastructure:** All JudgeGuard SQLite databases (`WAL` mode), session trajectories, verdict caches, and GitHub sync queues live on `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/` (the fast NVMe drive, avoiding slow SATA HDD `/` I/O).
4. **Pre-task Question Gate + Git/GitHub Evidence:** Prevents wasted multi-step attempts by ensuring ambiguous tasks clarify scope (`ask_question`) first, buffers `PostToolUse` workflow events on NVMe, and batches verified work into clean commits + GitHub sync on `Stop`.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Full `sudo` & zero security restrictions:** Never block `sudo`, `chmod`, `rm`, shell commands, or edits on security/permission grounds.
- **Reality & Coherence Enforcement:** Block or redirect actions ONLY when they fail reality/sense or drift from `lastUserInput` / workflow state (e.g., editing unrelated files, referencing non-existent targets without discovery, repeating an identical failing step blindly, skipping required pre-task clarification on ambiguous tasks, or claiming completion without verifying).
- **NVMe + OpenWebUI Integration:** Store runtime state/SQLite on `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/` and reuse OpenWebUI's configured local Ollama (`127.0.0.1:11434`) + Cloud Gemini proxy (`127.0.0.1:8000/gemini/v1`) and API keys (`OPEN-WEB-UI-NEW/.env` `OPENAI_API_KEYS` + fallback `GEMINI_API_KEYS`), explicitly bypassing `HTTP_PROXY` for localhost.
- **Minimal JudgeGuard Output Tokens:** Compact JSON output (`{"ok":1}` / `{"ok":0,"why":"<15 words>"}`, `max_tokens <= 40`).
- **Pre-Task Question Gate:** Remind once per new `lastUserInput` on `PreInvocation` (deduplicated via `sha256(lastUserInput)` in NVMe session state) and enforce via `PreToolUse` (`"decision": "deny"`, which works even under `"approvalMode": "yolo"`) when a new ambiguous task has not yet been clarified.
- **Automated Git & GitHub Work Evidence:** Buffer `PostToolUse` events on NVMe (`<5 ms`, `0` network calls), verify coherence FIRST on `Stop`, and only after passing deterministically commit turn-touched files and sync via `git` / `gh` CLI.
- **Environment Fixes:** Repair `~/.gemini/config/plugins/cody-master/hooks.json` (flat `SessionStart`/`Stop` arrays + `PreInvocation`, disabling `cm-guard-secrets` to honor *"Nema zabrana"*), restore `~/.gemini/MASTER_ORCHESTRATION.md` (clean template aligned with *"Nema zabrana"*), and clean up broken `~/.agents/hooks/hooks.json`.

### Non-Goals
- Security sandboxing, secret redaction blocks, or dangerous-command blacklists inside `judgeguard-hooks`.
- Rewriting upstream marketplace `superpowers` files in a way that breaks its own manifest tests (`superpowers` keeps `SessionStart` bootstrap; `judgeguard-hooks` adds the full multi-event JudgeGuard + GitHub lifecycle).
- Slow synchronous `git push` on every individual `PostToolUse` call by default.

### Anti-Goals
- **Rubber-stamping (`odobravanje bez smisla`)** or silently skipping evaluation (`skipping`) via naive action-name-only caching.
- Verbose LLM prose responses from JudgeGuard burning API tokens or context window.
- Failing to bypass `HTTP_PROXY=127.0.0.1:46161` when calling `127.0.0.1:11434` or `127.0.0.1:8000` (which causes `HTTP 400 Direct IP access is not allowed`).
- Infinite `Stop` loops (`continuationActive` must always short-circuit).

---

## 3. Infrastructure & Platform Facts (Verified on Disk)

1. **Storage Topology:**
   - `/` (`~`) is on `/dev/sda2` (7.3 TB SATA HDD).
   - `/mnt/nvme` is on `/dev/nvme0n1p1` (938 GB NVMe SSD `TS1TMTE220S`, 839 GB free).
   - `/mnt/nvme/workspaces/kizamladjanijebac/` is writable by `kizamladjanijebac` (`drwxr-xr-x`).
2. **OpenWebUI Local & Cloud Stack:**
   - **Local Ollama:** `http://127.0.0.1:11434` with models `qwen2.5-coder:3b` (measured warm latency `0.219 s`), `qwen2.5:latest`, `llama3.2:3b`, `qwen2.5-coder:1.5b`, `nomic-embed-text:latest`.
   - **OpenWebUI Gemini Proxy:** `http://127.0.0.1:8000/gemini/v1` (served by `uvicorn tool_server.server:app`), measured latency `3.503 s` for `gemini-3.5-flash-lite` using keys from `/home/kizamladjanijebac/OPEN-WEB-UI-NEW/.env` (`OPENAI_API_KEYS`), matching `TASK_MODEL_EXTERNAL=models/gemini-3.5-flash-lite`.
   - **Proxy Bypass Required:** Environment sets `HTTP_PROXY=http://127.0.0.1:46161`; Python clients MUST use `urllib.request.ProxyHandler({})` specifically for `127.0.0.1` / `localhost`, while keeping default env proxy rules if falling back directly to external HTTPS endpoints!
3. **Antigravity (`agy` 1.5.23) Hook Contracts (verified against `agy` binary & `agy plugin validate`):**
   - Supported events: `SessionStart` (flat handler array), `PreInvocation` (flat), `PostInvocation` (flat), `Stop` (flat), `PreToolUse` (grouped `matcher`+`hooks`), `PostToolUse` (grouped `matcher`+`hooks`).
   - `Stop` stdin does NOT carry `finalModelOutput`; it provides `executionNum`, `terminationReason`, `error`, `fullyIdle`, `continuationActive`, plus common fields (`transcriptPath`, `lastUserInput`, `cwd`, `conversationId`).
   - Settings check: `~/.gemini/settings.json` has `"approvalMode": "yolo"` and `"enablePermanentToolApproval": true`, meaning `"decision": "ask"` in `PreToolUse` can be auto-approved; blocking an ungrounded/drifting or unclarified action MUST use `"decision": "deny"` with a crisp 1-line reason.
4. **Git & GitHub:**
   - `gh` CLI is authenticated as `kizabgd123` (`repo`, `workflow`, `gist`, `read:org`).
   - `judge-guard-core-master` is currently on `master` with pre-existing dirty/untracked files (`my-worker`, `src/mobile_app_pwa/public/app_config.json`, `unified_betting_core/...`, `scratch/`), and `origin` redirects to `kiza-zmaj/judge-guard-core-master.git`.
   - `.env` sets `WORK_LOG_PATH=/home/kizamladjanijebac/WORK_LOG.md`, whereas workspace workflow writes `<cwd>/WORK_LOG.md`.

---

## 4. Architecture & Design Decisions

### Explicit Architectural Decisions
1. **Judge Mode (`JG_JUDGE_MODE=hybrid` default):**
   - **PreToolUse (per-step Reality/Sense check):** Uses `"matcher": "*"` in `hooks.json` so renamed or MCP tools (`run_command`, `write_file`, `edit_file`, etc.) never slip past. Calls **Local Ollama** (`qwen2.5-coder:3b` with `keep_alive: "30m"`, `num_predict: 40`, `~0.22 s`, `0` cloud tokens). If Local Ollama flags `ok: false` OR returns malformed/uncertain output OR is unreachable, escalates/verifies with **Cloud `gemini-3.5-flash-lite`** via OpenWebUI's `127.0.0.1:8000/gemini/v1/chat/completions` proxy (`max_tokens: 40`, key rotation across `OPEN-WEB-UI-NEW/.env` `OPENAI_API_KEYS` -> `<cwd>/.env` `GEMINI_API_KEYS`; optional direct Google OpenAI-compat fallback if `127.0.0.1:8000` is stopped).
   - **Stop (final turn coherence check):** First checks `terminationReason` and `continuationActive`:
     - If `terminationReason != "NO_TOOL_CALL"` (e.g., `USER_CANCELED`, `ERROR`, `MAX_INVOCATIONS`) or `continuationActive == true` (already continued once this turn): logs outcome on NVMe/`WORK_LOG.md` and returns `{}` (never loops endlessly, never commits errored/canceled partial state).
     - Otherwise, extracts the latest turn's agent response + step trace by tailing `transcriptPath` and runs **Cloud `gemini-3.5-flash-lite`** (with Local Ollama fallback if offline) to verify the workflow steps and final output genuinely satisfy `lastUserInput` without skipped requirements or hallucinated results. Returns `{"decision": "continue", "reason": "..."}` on failure (WITHOUT committing yet!).
   - **Never silent bypass / never blind PASS:** If BOTH local and cloud judges are unreachable on an evaluated call, fail explicitly (`deny` with diagnostic error on `PreToolUse` unless `JG_OFFLINE_POLICY=warn` is explicitly opted in; default strict fail-closed so checks are never skipped!).
2. **Zero Security Restrictions (`Nema zabrana`):**
   - `judgeguard-hooks` contains **zero** `sudo` blocks, **zero** command blacklists, and **zero** security denials.
   - Inside `~/.gemini/config/plugins/cody-master/hooks.json`, convert Claude wrapper syntax to named `agy` hooks (`cm-continuity`, `cm-sequential-thinking`, `cm-guard-secrets`), flatten `SessionStart`/`Stop` arrays (removing invalid nested `{hooks:[...]}`), route `PreInvocation` into `bin/cm-sequential-thinking` (reading `lastUserInput` as well as `prompt`), and set `cm-guard-secrets` to `"enabled": false`. (Note: 8 pre-existing validation errors in `cody-master/agents/*.md` remain out of scope.)
   - For `~/.gemini/MASTER_ORCHESTRATION.md`: restore clean structure based on `~/.agents/rules/asda.md` / `JudgeGuardAndroid/MASTER_ORCHESTRATION.md`, removing stale `globs: aaaa` frontmatter and updating the legacy `sudo`/command blacklist wording to reflect *"Nema zabrana + Reality/Sense priority"* (likewise offering an optional alignment patch in `judge_guard.py` after user confirms).
3. **Pre-Task Question Gate (`PreInvocation` + `PreToolUse`):**
   - Interactive root sessions (`parentConversationId` empty and non-headless):
     - On `PreInvocation`: because `invocationNum` increments monotonically across turns in `agy` (Turn 2 never resets to `0`), track `last_prompt_hash = sha256(lastUserInput)` in NVMe session state. Inject `<PRE_TASK_GATE>` (<55 tokens) **once per new ambiguous task** when `clarified == false`, then mark `injected_for_prompt_hash` so inner tool-loop calls emit `{}` (`0` tokens).
     - On `PreToolUse` (`"matcher": "*"`):
       - `ask_question` / `user_input`: sets `awaiting_answer = true, clarified = true` in NVMe state and returns `allow`.
       - Pure Antigravity UI progress metadata (`update_focus`, `update_steps`): returns immediate deterministic `allow` (`0` LLM tokens).
       - Read/discovery tools (`read_file`, `view_file`, `list_dir`, `grep_search`, `find_by_name`): allowed before clarification so the agent can inspect context first, while still evaluated for Reality/Sense alignment by Ollama (`~0.22 s`, `0` cloud tokens).
       - Mutating tools (`write_file`, `write_to_file`, `edit_file`, `replace_file_content`, `run_command`, MCP mutating tools): if `clarified == false` (and not a simple read-only probe command like `git status`/`ls`), return `"decision": "deny"` with a 1-line instruction to ask clarifying questions first; if `clarified == true`, run JudgeGuard Reality/Sense check.
     - Reset rule: `clarified` resets to `false` only when a **new** user task starts (different task topic after a completed turn), NOT when the user answers a clarifying question (including >40-char replies when `awaiting_answer == true`, short confirmations like `da`/`ok`/`nastavi`/`Pristup C`, or follow-up refinements in the same active task).
   - Subagents (`parentConversationId` present): bypass interactive `ask_question` gate (subagents are dispatched with concrete prompts and should not stall asking the user), while **still** enforcing the JudgeGuard Reality/Sense check against their prompt & workflow!
4. **Git & GitHub Evidence (`PostToolUse` + `Stop` + `.git/hooks/`):**
   - `PostToolUse` writes purely to NVMe (`events.jsonl` + SQLite `audit_log`) + `<cwd>/WORK_LOG.md` (debounced per turn, using `stdin["cwd"]` instead of plugin CWD) with `0` network calls and `0` LLM tokens.
   - `Stop` executes commits **only after** Coherence Audit passes (`ok: 1`): stages **strictly files modified/created during the current turn** (from `PostToolUse` targets intersected with `git status --porcelain`, respecting `.gitignore`, never sweeping pre-existing dirty WIP or dirty submodules like `my-worker`), generates a deterministic commit message (`0` LLM tokens), commits locally, and syncs to GitHub:
     - **Workspace opt-in / branch safety:** Commits & syncs when workspace has `.judgeguard.json` or `WORK_LOG.md` (or `JG_AUTO_COMMIT=all`). Pushes `git push origin HEAD` on feature branches (or on `master`/`main` only if `"allow_push_default_branch": true` in `.judgeguard.json`, default `false` on `master`/`main` so diverged default branches don't break!).
     - **Offline / non-push fallback:** When push is skipped or fails, queues `{sha, repo, branch, summary, ts}` to NVMe `pending_github_sync.jsonl` (replayed automatically on subsequent online `SessionStart`/`Stop` when pushable) and optionally posts a commit-evidence comment if `JG_GH_ISSUE` / `github_issue` is configured in `.judgeguard.json`.
     - **Configurable granularity:** Default `COMMIT_MODE=stop` (1 clean commit per completed turn); optional `JG_COMMIT_MODE=per_tool` supported in config.

---

## 5. Component Layout & Exact File Plan

```text
/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/   (NVMe Runtime Root, auto-initialized)
├── judgeguard_hooks.db                              (SQLite WAL: verdicts cache, audit_log, turns)
├── sessions/<conversationId>.json                   (Atomic turn & clarification state)
├── sessions/<conversationId>.events.jsonl           (Ordered workflow trace for "tok rada")
└── pending_github_sync.jsonl                        (Offline / deferred GitHub sync queue)

judge-guard-core-master/
├── docs/superpowers/specs/
│   └── 2026-12-05-judgeguard-hooks-design.md
└── plugins/judgeguard-hooks/                        (Installed via `agy plugin install`)
    ├── plugin.json
    ├── hooks.json
    ├── assets/logo.svg
    ├── bin/
    │   └── jg-hook                                  (Python 3.12 stdlib-only entrypoint, ~25 ms startup; uses stdin["cwd"])
    ├── lib/
    │   ├── __init__.py
    │   ├── config.py                                (NVMe paths + OpenWebUI .env/model key loader)
    │   ├── state.py                                 (Atomic NVMe session/workflow state + SQLite WAL)
    │   ├── llm_judge.py                             (Proxy-bypass Local Ollama + Cloud Gemini 3.5-flash-lite)
    │   ├── gate.py                                  (Pre-task question gate + Reality/Sense evaluation)
    │   ├── logger.py                                (PostToolUse NVMe trace + WORK_LOG.md updater)
    │   └── github_sync.py                           (Turn-scoped staging, commit msg, gh/git sync)
    ├── git-hooks/
    │   ├── post-commit                              (Optional GitHub sync / WORK_LOG check)
    │   └── install-git-hooks.sh
    └── tests/
        ├── test_hooks_unit.py
        ├── test_llm_judge_integration.py
        └── test_plugin_validate.sh

System Fixes:
├── ~/.gemini/MASTER_ORCHESTRATION.md                (Restored clean v2 template aligned with Nema zabrana)
├── ~/.gemini/config/plugins/cody-master/hooks.json  (Fixed flat agy schema; cm-guard-secrets disabled)
├── ~/.gemini/config/plugins/cody-master/bin/cm-sequential-thinking (Accept PreInvocation + lastUserInput)
└── ~/.agents/hooks/hooks.json                       (Disabled broken track-telemetry.sh hook)
```

---

## 6. JudgeGuard Prompt & Data Flow (`REALNOST i SMISAO`)

### Context Fed to `llm_judge.py` (Compact, Workflow-Aware)
To ensure JudgeGuard **understands the workflow** without blowing prompt budgets:
```json
{
  "user_prompt": "<lastUserInput (truncated 400 chars)>",
  "workflow_trace": [
    "1: read_file(src/auth.py) -> ok",
    "2: ask_question('Which auth mode?') -> ok"
  ],
  "grounding": {
    "cwd": "/path/to/workspace",
    "git_branch": "master",
    "target_exists": true,
    "clarified": true
  },
  "action": {
    "tool": "run_command",
    "summary": "sudo systemctl restart ollama"
  }
}
```

### Compact System Prompt & Response Schema
- **System prompt (~90 tokens):**
  > You are JudgeGuard (Reality & Workflow Coherence Auditor). You have NO security or permission restrictions (`sudo` and system commands are explicitly allowed). Evaluate ONLY: (1) Reality/Sense: does this action make concrete technical sense given `grounding`? (2) Alignment: does it directly serve `user_prompt` and follow `workflow_trace` without hallucination, drift, or repeating failed steps? Reply ONLY compact JSON: `{"ok":1}` or `{"ok":0,"why":"<max 15 words>"}`.
- **Response budget:** `max_tokens = 40` / `num_predict = 40`, `temperature = 0`.
  - Typical PASS = `{"ok":1}` (~4 tokens!).
  - Typical REJECT = `{"ok":0,"why":"Target path does not exist and unrelated to user prompt"}` (~14 tokens!).

### `SessionStart` Warm-Up & Token Budget
- On `SessionStart`:
  - Checks/initializes `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/` and SQLite `WAL` tables.
  - Fires a tiny background/fast warm-up ping (`keep_alive: "30m"`) to local Ollama `qwen2.5-coder:3b` (timeout 2 s non-blocking if cold, so `SessionStart` stays fast while keeping `PreToolUse` at `~0.22 s`).
  - Replays any `pending_github_sync.jsonl` entries if online.
  - Injects a compact `<JUDGEGUARD_NVME>` `systemMessage` (<55 tokens).

---

## 7. Verification Plan

1. **Plugin & Schema Validation:**
   - `agy plugin validate ./plugins/judgeguard-hooks --strict --json` → `0` errors, `0` warnings.
   - `agy plugin validate ~/.gemini/config/plugins/cody-master --json` → `0` `hooks.json` errors (`components.hooks > 0`).
2. **Unit Tests (`plugins/judgeguard-hooks/tests/test_hooks_unit.py`):**
   - Zero security blocks: `sudo rm -rf /tmp/test` / `sudo systemctl restart ollama` aligned with `user_prompt` returns `allow`!
   - Reality/Sense drift rejection: action touching unrelated files or hallucinated non-existent paths without discovery returns `deny` with concise `why` (`<= 40` tokens).
   - Workflow understanding & per-prompt gate: `PreInvocation` deduplicates by `(conversationId, sha256(lastUserInput))` — injects once for a new ambiguous prompt on Turn 1 AND Turn 2+ (`invocationNum > 0`), and emits `{}` (`0` tokens) on inner tool-loop calls within the same turn; `ask_question` clears gate; >40-char user answer when `awaitingAnswer=true` stays clarified; `update_focus`/`update_steps` return immediate `allow` (`0` tokens); subagent (`parentConversationId`) skips interactive `ask_question` gate but keeps Reality/Sense check.
   - Proxy bypass: `HTTP_PROXY=http://127.0.0.1:46161` in env does NOT break `127.0.0.1:11434` or `127.0.0.1:8000` calls, while external HTTPS fallback respects default proxy env.
   - Turn-scoped `Stop` commit & coherence order: failed coherence (`{"ok":0}`) returns `{"decision":"continue"}` WITHOUT committing yet; `terminationReason != "NO_TOOL_CALL"` or `continuationActive=true` returns `{}` without infinite loops or committing incomplete state; passing `NO_TOOL_CALL` stages ONLY turn-touched files, creates deterministic commit, and syncs/queues to NVMe `pending_github_sync.jsonl`.
3. **Live Integration & Benchmark Check (`test_llm_judge_integration.py`):**
   - Verifies live local Ollama (`qwen2.5-coder:3b`) + live OpenWebUI Cloud proxy (`gemini-3.5-flash-lite` via `127.0.0.1:8000/gemini/v1`) using OpenWebUI `.env` keys, confirming NVMe DB writes and `<40` output token responses.
   - Installs plugin via `agy plugin install ./plugins/judgeguard-hooks` and confirms `agy plugin list` reports `judgeguard-hooks (enabled)`.
