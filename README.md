# JudgeGuard Core

Execution verification, lifecycle hook auditing, and fail-closed governance tooling for AI coding and tool-using agents.

## Repository Architecture

This repository contains three JudgeGuard implementations tailored to different execution models, alongside supporting runtime packages and research experiments:

| Component | Path | Purpose | Policy Model |
| :--- | :--- | :--- | :--- |
| **Root CLI & Core** | [`judge_guard.py`](judge_guard.py), [`src/antigravity_core/`](src/antigravity_core/) | Multi-layer pre-action CLI gate and orchestration helpers | Requires recent `WORK_LOG.md` update and intent alignment (`Nema zabrana` by default; `JG_LEGACY_SECURITY=1` enables legacy regex blocks) |
| **Antigravity Lifecycle Plugin** | [`plugins/judgeguard-hooks/`](plugins/judgeguard-hooks/) | Antigravity IDE/CLI hook suite (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`) | Workflow coherence & reality-grounding auditor (direct Gemini `PreToolUse`, isolated Codex CLI `Stop`, deterministic watchdog, 0 local models) |
| **MCP Streamable HTTP Server** | [`packages/judgeguard_mcp_server/`](packages/judgeguard_mcp_server/) | FastAPI MCP server (`2025-11-25`) and simulator UI | Strict fail-closed 4-stage pipeline (`FastGate`, local policy grounding, optional AWS Bedrock evaluation, `FailSafeAudit`) |

Remaining repository modules outside the JudgeGuard runtime include [`research/`](research/) (`friction_logs/`, `phase0_scoping/`–`phase3_validation/`, `kaggle_biohub/`), [`src/kaggle_stream/`](src/kaggle_stream/), [`src/kick/`](src/kick/), [`src/physionet_ecg/`](src/physionet_ecg/), and standalone root utility scripts/notebooks (`research_pipeline.py`, `nlm_orchestrator.py`, `guardian_agent_demo.py`, `deployment_pipeline.py`, `gemini_cli.sh`, `qwen_cli.sh`).

---

## 1. Root Project (`judge_guard.py` & `src/antigravity_core/`)

### What It Does

`judge_guard.py` provides a synchronous CLI pre-action check (`python3 judge_guard.py '<action>'`):

- **Layer 0 (`_check_work_log`):** Verifies that `WORK_LOG.md` contains an active `🟡` / `starting` entry modified within the last `120` seconds.
- **Layer 00 (`_is_dangerous_command`):** Under the default `Nema zabrana` policy, `sudo` and system commands are permitted. Setting `JG_LEGACY_SECURITY=1` restores legacy destructive command regex checks.
- **Layer 0.1 (`ResearchPipeline`):** Stores/checks cached verification state in `research.db` (SQLite).
- **Layer 1:** Restricts `run_command` / `shell` actions during Phase 0/1 planning states.
- **Layer 2 (`mobile_bridge`):** Writes JSON verdict telemetry to runtime `src/mobile_app_pwa/public/app_config.json` dynamically via `_ensure_public_dir()` (gitignored; the standalone PWA frontend was removed from the repository).
- **Layer 3 (`calculate_drift_score` & `BlockJudge`):** Computes lexical drift against `PROJECT_ESSENCE` (blocks when drift score `>= 0.40`) and consults `BlockJudge` (`src/antigravity_core/judge_flow.py`) via `GeminiClient` (`src/antigravity_core/gemini_client.py`).

`src/antigravity_core/` also includes `guardian_agent.py`, `notion_client.py`, `unified_runner.py` (`UnifiedProductionRunner`), and `kritic_pipeline.py` (a LangGraph pipeline using `gemini-3.5-flash-lite`; note `kritic_pipeline.py` imports `langgraph`, `langchain_core`, `langchain_google_genai`, and `langchain_openai`, which must be installed separately as they are not listed in `requirements.txt`).

### Running & Testing

```bash
# Install core dependencies
pip install -r requirements-judgeguard.txt

# Run pre-action gate
python3 judge_guard.py "Verify action"

# Run root unit and security policy tests
.venv/bin/pytest tests/test_judge_guard.py tests/test_judge_guard_security.py -v
```

`tests/live_8stage_probe.py` exercises live multi-stage probing when API credentials are available, `package.json` provides `npm run probe` / `npm run health` wrappers around `src/antigravity_core/unified_runner.py`, and [`LICENSE`](LICENSE) / [`.licenses/`](.licenses/) preserve repository license files.

---

## 2. Antigravity Plugin (`plugins/judgeguard-hooks/`)

`plugins/judgeguard-hooks/` (v1.0.0) is implemented in Python 3.12 standard library only (no external pip dependencies) and dispatches Antigravity lifecycle hooks through `plugins/judgeguard-hooks/bin/jg-hook`:

- `SessionStart` (`15s` timeout)
- `PreInvocation` (`10s` timeout)
- `PreToolUse` (matcher `*`, `35s` timeout)
- `PostToolUse` (matcher `*`, `10s` timeout)
- `Stop` (`135s` timeout)

Persistent state, SQLite WAL telemetry, and audit JSONL logs are stored under `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard` (or configured `nvme_dir` from global config / environment).

### Deterministic Checks vs. Gemini / Codex Calls

| Stage / Mechanism | Execution Type | Behavior & Constraints |
| :--- | :--- | :--- |
| **Question & Clarification Gate** (`lib/gate.py`, `lib/logger.py`) | **Deterministic** | Injects `<PRE_TASK_GATE>` once per task hash in `PreInvocation`; requires clarification before mutating tools. Sets `clarified=True` on `PostToolUse` for `ask_question` / `user_input` (when `not err`) or on user follow-up while `awaiting_answer=True`. Preserves state across `Stop` retries via `is_hook_continuation`. |
| **Shell & Tool Classification** (`lib/gate.py`, `lib/llm_judge.py`) | **Deterministic** | Fast-allows `ui_meta` (`update_focus`, `update_steps`) and read-only tools/commands. `_split_shell_segments()` parses compound commands across `&&`, `\|\|`, `;`, and `\|` while treating `$(`, backticks, heredocs, and file redirections as non-read-only. |
| **Repetition & Trace Grounding** (`lib/gate.py`, `lib/llm_judge.py`, `lib/logger.py`, `lib/github_sync.py`) | **Deterministic** | Detects `repeats_failed_step` loops (`ByteOffset`-aware `_summarize_action`), preserves up to `24` filtered non-`ui_meta` `workflow_trace` entries plus `git_head`, summarizes `run_command` output head+tail, and reads `tail_transcript()` (`transcript_full.jsonl` preferred, up to `4000` chars). |
| **Local Model Runtime** | **None (`0` local models)** | No local LLM (Ollama) calls are made; `warm_ollama` is a no-op. |
| **Watchdog Recovery** (`lib/supervisor.py`) | **Deterministic Python** | `consult_deterministic_watchdog` allows at most `MAX_RETRIES = 1` retry; on the second consecutive `Stop` failure, locks the NVMe session (`workflow_locked=True`) and emits `[JudgeGuard HARD HALT]` until unlocked via `ask_question` or user resolution text. |
| **SSRF Allowlist & Config Scope** (`lib/config.py`) | **Deterministic** | `is_allowed_endpoint_url()` permits only `https://generativelanguage.googleapis.com` and loopback hosts. Workspace `.judgeguard.json` files cannot override API URLs, `api_keys`, `nvme_dir`, or `no_fallback`. |
| **Optional Guardian Bridge** (`lib/guardian_bridge.py`) | **Deterministic** | Enabled by default (`JG_ENABLE_GUARDIAN=1`). Delegates to standalone `~/.gemini/config/plugins/judge-guard/hooks/hook_guardian.py` if installed (path validation, Read-Before-Edit, error loop breaker, non-`sudo` catastrophic patterns). |
| **PreToolUse Mutating Judge** (`lib/llm_judge.py`) | **Direct Google Gemini API** | Calls `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` (`cloud_model=gemini-3.5-flash-lite`, `no_fallback=True`, `cloud_proxy_url=""`). Explicitly permits `sudo` and new file creation (`write_file` / `write_to_file` with `is_new_file=true`). |
| **Stop Audit Judge** (`lib/llm_judge.py`) | **Isolated Codex CLI Sandbox** | On eligible `Stop` turns (`NO_TOOL_CALL`, `fullyIdle != false`, not `STOP_AFTER_CONTINUE`), executes `codex exec --ephemeral --skip-git-repo-check --sandbox read-only --color never --json -m gpt-5.6-terra` inside Open Terminal (`http://127.0.0.1:8003/execute`, `cwd=/tmp`, `codex_timeout=60.0s`). **No Gemini fallback on `Stop`**: failures go through the deterministic watchdog retry/halt path. |
| **Turn-Scoped Git Sync** (`lib/github_sync.py`, `git-hooks/`) | **Deterministic** | Commits only files touched during the turn (`git commit -m ... -- <stage_files>`), resets `STOP_AFTER_CONTINUE`, and skips default-branch auto-push unless `allow_push_default_branch=true`. `git-hooks/install-git-hooks.sh` installs a `post-commit` hook logging SHAs to `WORK_LOG.md`. |

### What the Plugin Blocks, Allows, and Where Its Protection Ends

- **Not a security sandbox:** By design (`Nema zabrana`), aligned `sudo` commands and mutating tool calls are **allowed** once clarified and judged coherent with the task.
- **What it blocks:**
  - Unclarified mutating actions on a new task when the Question Gate has not yet resolved `clarified=True`.
  - Mutating actions deemed off-task or incoherent by `PreToolUse` Gemini audit (or when `PreToolUse` fails closed under `offline_policy=deny` due to missing keys/network failure).
  - Premature or misleading agent termination when the isolated Codex CLI `Stop` judge flags truncated answers, unverified edits, or unmet requests — escalating to `[JudgeGuard HARD HALT]` after 1 failed retry.
  - Infinite read retry loops (`repeats_failed_step`) and SSRF endpoint redirection via untrusted workspace `.judgeguard.json`.
  - Non-`sudo` catastrophic shell patterns and Read-Before-Edit violations **only if** the separate standalone `judge-guard` plugin's `hook_guardian.py` is installed.
- **Boundaries & limitations:**
  - If the Gemini endpoint is unreachable or all keys fail, `PreToolUse` mutating calls are blocked under default `offline_policy=deny`; read-only calls still pass.
  - If the loopback Open Terminal Codex service (`127.0.0.1:8003`) is unavailable, `Stop` triggers 1 retry then `HARD HALT` (no Gemini fallback).
  - Auto-commit is active whenever `WORK_LOG.md` or `.judgeguard.json` exists in the repo (or `JG_AUTO_COMMIT=all`); set `JG_AUTO_COMMIT=off` to disable.

### Installation, Validation & Testing

```bash
# Install plugin into Antigravity
agy plugin install ./plugins/judgeguard-hooks

# Validate plugin manifest and hooks strictly
agy plugin validate plugins/judgeguard-hooks --strict --json
# Or via included helper script:
bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh

# Run offline deterministic unit tests
PYTHONPATH=plugins/judgeguard-hooks .venv/bin/pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -v

# Run live Gemini + isolated Codex (:8003) integration tests (requires credentials & :8003 server)
PYTHONPATH=plugins/judgeguard-hooks .venv/bin/pytest plugins/judgeguard-hooks/tests/test_llm_judge_integration.py -v
```

---

## 3. MCP Streamable HTTP Server (`packages/judgeguard_mcp_server/`)

### What It Does

`packages/judgeguard_mcp_server/` (v1.0.0) runs a FastAPI/Uvicorn server on port `8765` implementing the MCP `2025-11-25` Streamable HTTP specification:

- **Endpoints:** `POST /mcp` (JSON-RPC 2.0), `GET /mcp` (SSE stream), `GET /health`, and `/` or `/simulator` (`static/index.html`).
- **MCP Tools:** `judgeguard_verify_action`, `judgeguard_notebooklm_rag`, `judgeguard_audit_context`, `judgeguard_record_friction`, `judgeguard_get_status`, `judgeguard_bedrock_evaluate`.
- **`FailClosedGovernancePipeline` (`fail_closed_pipeline.py`):** Evaluates actions across four stages:
  1. `FastGate`: regex gate for high-risk patterns (`sudo`, `rm -rf /`, destructive DB operations, sensitive actuators, financial patterns).
  2. `GroundedRetrieve`: `PolicyGroundingClient` (`rag_client.py`) querying a deterministic local policy corpus.
  3. `Evaluate`: `AWSBedrockSafetyClient` (`bedrock_client.py`) invoking Claude 3.5 Sonnet / Titan when `AWS_ACCESS_KEY_ID` or `AWS_PROFILE` is configured, or using deterministic local evaluation otherwise.
  4. `FailSafeAudit`: fails closed on malformed outputs, `risk_score >= 0.50`, `confidence < 0.95`, or unconfirmed sensitive actuators.

### Running & Testing

```bash
pip install -e packages/judgeguard_mcp_server/
python3 packages/judgeguard_mcp_server/server.py
# Or console script entrypoint:
judgeguard-mcp

# Run MCP server and protocol unit tests
PYTHONPATH=packages/judgeguard_mcp_server .venv/bin/pytest packages/judgeguard_mcp_server/test_server.py packages/judgeguard_mcp_server/test_protocol.py -v
```

---

## Integrations & Credentials

| Feature | Required Service / Binary | Environment Variables / Config Locations |
| :--- | :--- | :--- |
| **Root `judge_guard.py`** | Google Gemini API (for Layer 3 `BlockJudge`) | `GEMINI_API_KEY` (env or `.env`); `JG_LEGACY_SECURITY=1` (optional security regex opt-in) |
| **`plugins/judgeguard-hooks` `PreToolUse`** | Google Gemini API (`generativelanguage.googleapis.com`) | `JG_API_KEYS` (comma-separated) or `api_keys` in `~/.gemini/judgeguard.json`, `OPEN-WEB-UI-NEW/.env`, or `<cwd>/.env` |
| **`plugins/judgeguard-hooks` `Stop`** | Local Open Terminal + Codex CLI (`http://127.0.0.1:8003/execute`, model `gpt-5.6-terra`) | `JG_CODEX_TERMINAL_KEY`, `codex_terminal_key` in `~/.gemini/judgeguard.json`, or `FKSAVA45_OPEN_TERMINAL_API_KEY` / `OPEN_TERMINAL_API_KEY` in `OPEN-WEB-UI-NEW/.env` |
| **`plugins/judgeguard-hooks` Controls** | Local NVMe disk & `git` | `JG_AUTO_COMMIT=off\|all`, `JG_ENABLE_GUARDIAN=0\|1`, `allow_push_default_branch` in config |
| **`packages/judgeguard_mcp_server`** | Optional AWS Bedrock Runtime | `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or `AWS_PROFILE` (runs deterministic local evaluator if unset) |
| **Repository Specs & Plans** | Design specification and implementation plan | [`docs/superpowers/specs/2026-12-05-judgeguard-hooks-design.md`](docs/superpowers/specs/2026-12-05-judgeguard-hooks-design.md), [`docs/superpowers/plans/2026-12-05-judgeguard-hooks.md`](docs/superpowers/plans/2026-12-05-judgeguard-hooks.md) |
