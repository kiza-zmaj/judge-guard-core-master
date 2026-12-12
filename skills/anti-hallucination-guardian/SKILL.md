---
name: anti-hallucination-guardian
description: >-
  Use when setting up, debugging, or verifying JudgeGuard's anti-hallucination,
  read-before-edit, context-drift prevention, verification-stop hooks, or
  configuring optional provider API keys and live model selection in the
  judge-guard plugin.
---

# Anti-Hallucination Guardian Skill

JudgeGuard provides deterministic, zero-network anti-hallucination and directional reminders via Antigravity's `hooks.json` lifecycle (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`), plus optional API key & live model selection.

## Core Capabilities

1. **Path & Read-Before-Edit Grounding (`PreToolUse` + `PostToolUse`):** Prevents editing non-existent (guessed) paths and requires reading existing files before modifying them.
2. **Debounced Direction Compass (`PreInvocation`):** Re-anchors the active turn goal once per turn (`invocationNum == 0`) without flooding intermediate tool rounds.
3. **Error-Loop Breaker (`PostToolUse` -> `PreInvocation`):** Detects `>= 2` consecutive errors on the same tool/target and injects a one-shot diagnostic reminder.
4. **Verification Stop Gate (`Stop`):** Reminds once if code/config files were edited without running checks afterwards (guarded by `continuationActive`).
5. **Live Guardian Monitoring (`Sidecar` + `MCP App` + `PLUGIN_DATA` Telemetry):**
   - Every lifecycle hook emits structured live events to `PLUGIN_DATA/live_events.jsonl` and `PLUGIN_DATA/sessions_index.json` (plus `.hook_state.json`).
   - Open the **[JudgeGuard Live Guardian](sidecar://judge-guard/model_config/)** side pane for real-time SSE streaming of Direction Compass goals, Read-Before-Edit grounding, unverified edits, and blocked/steered events, plus optional API key & model selection.
   - Or invoke `get_guardian_status` / `get_guardian_events` / `verify_action` via the `judge-guard_models` MCP server (which also provides the **JudgeGuard Live** MCP App in the `+` menu and sidebar).

## Workspace Repository

Main source & tests live in `c:\Users\kiza1\Desktop\judge-guard-core-master`:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_hook_guardian.py tests/test_judge_guard.py tests/test_judge_guard_security.py tests/test_judge_flow.py tests/test_research_pipeline.py -v
```
