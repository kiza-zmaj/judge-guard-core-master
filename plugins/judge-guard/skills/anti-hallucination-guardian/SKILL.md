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

Main source & tests live in this repository (`judge-guard-core-master`, `plugins/judge-guard` and `plugins/judgeguard-hooks`):

> [!NOTE]
> `plugins/judge-guard/hooks.json` sets `"enabled": false` to avoid double-running hooks; `plugins/judgeguard-hooks` invokes `hook_guardian.py` directly via `lib/guardian_bridge.py`.

```bash
# JudgeGuard hooks + Guardian bridge unit tests & strict validation
JG_GUARDIAN_HOOKS_DIR="$PWD/plugins/judge-guard/hooks" \
  python3 -m unittest discover -s plugins/judgeguard-hooks/tests -p 'test_hooks_unit.py' -v
bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh
agy plugin validate plugins/judge-guard --strict --json

# Core JudgeGuard tests
pytest tests/test_judge_guard.py tests/test_judge_guard_security.py tests/test_judge_flow.py tests/test_research_pipeline.py -v
```
