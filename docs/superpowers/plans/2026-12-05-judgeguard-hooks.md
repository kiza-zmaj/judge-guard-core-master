# JudgeGuard Reality & Coherence Hooks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and install the standalone `judgeguard-hooks` Antigravity plugin backed by NVMe storage and OpenWebUI local/cloud LLMs, repair `cody-master` and `.agents` hooks, and align `~/.gemini/MASTER_ORCHESTRATION.md` + `judge_guard.py` with the *"Nema zabrana + Realnost i Smisao"* policy.

**Architecture:** `plugins/judgeguard-hooks/bin/jg-hook` is a zero-dependency Python 3.12 stdlib CLI dispatcher invoked synchronously by `agy` (`1.5.23`) for `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, and `Stop`. Session trajectories, SQLite WAL state, and deferred GitHub sync queues live on NVMe (`/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/`); `PreToolUse` evaluates Reality, Sense, and Workflow alignment on Local Ollama (`qwen2.5-coder:3b`) with escalation to Cloud `gemini-3.5-flash-lite` via OpenWebUI's localhost proxy, while `Stop` verifies final turn coherence *before* writing `WORK_LOG.md`, creating a turn-scoped `git commit`, and syncing via Git/GitHub.

**Tech Stack:** Python 3.12 (stdlib only inside `plugins/judgeguard-hooks`: `sqlite3`, `urllib.request`, `subprocess`, `json`, `fcntl`, `hashlib`, `pathlib`, `re`), Bash, Antigravity CLI (`agy` 1.5.23), Ollama (`127.0.0.1:11434`), OpenWebUI Tool Server (`127.0.0.1:8000/gemini/v1`), Git & GitHub CLI (`gh`), `pytest` / `unittest`.

**Spec:** [`docs/superpowers/specs/2026-12-05-judgeguard-hooks-design.md`](../specs/2026-12-05-judgeguard-hooks-design.md)

## Global Constraints

- **Runtime constraints:** `plugins/judgeguard-hooks` MUST use Python 3.12 stdlib only (no third-party pip imports), resolve project root from `stdin["cwd"]` / `stdin["workspacePaths"][0]` (not plugin CWD), and default NVMe root to `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/` (overridable via `JG_NVME_DIR`).
- **Zero security bans (`Nema zabrana`):** Never block `sudo`, `chmod`, `rm`, or shell commands on security/permission grounds; inside `cody-master/hooks.json`, keep `cm-guard-secrets` set to `"enabled": false`.
- **Token & latency budget:** JudgeGuard system prompts stay compact; responses use `max_tokens=40` / `num_predict=40`, `temperature=0`, compact JSON `{"ok":1}` or `{"ok":0,"why":"<max 15 words>"}`; Ollama keeps `keep_alive="30m"`; approved tool calls inject `0` tokens.
- **Proxy rule:** `urllib.request.ProxyHandler({})` MUST be used exclusively for `127.0.0.1` / `localhost` (`11434` Ollama, `8000` OpenWebUI proxy); any direct external HTTPS fallback preserves default environment proxy settings.
- **Fail-closed & strict contracts:** When both Local and Cloud judges fail on an evaluated call, return `deny` (unless `JG_OFFLINE_POLICY=warn`). Blocking under `~/.gemini/settings.json` (`"approvalMode": "yolo"`) MUST emit `"decision": "deny"`. `hooks.json` uses flat arrays for `SessionStart`/`PreInvocation`/`Stop`, grouped `"matcher": "*"` for `PreToolUse`/`PostToolUse`, `logo: "assets/logo.svg"` in `plugin.json`, and must pass `agy plugin validate --strict --json` with `0` errors and `0` warnings.

## Review Focus

- **Malformed/truncated LLM JSON:** `qwen2.5-coder:3b` or `gemini-3.5-flash-lite` wrapping `{"ok":1}` in Markdown fences or truncating mid-string at `max_tokens=40` — must parse safely or escalate (`PreToolUse`), never silent-pass unparseable text (pinned in Task 3).
- **Missing `cwd`, missing `transcriptPath`, and concurrent hook writes:** Subagents or early lifecycle hooks omitting `cwd` or running parallel tool calls must fall back to `workspacePaths[0]`, use `fcntl.flock` + `os.replace` for session JSON, and `busy_timeout=5000` on SQLite WAL (pinned in Task 2).
- **Disguised writes in `run_command` pre-clarification:** Shell commands containing redirections (`>`, `>>`), `tee`, `sed -i`, `rm`, `mv`, `cp`, `python3 -c`, or `sudo tee` must trigger clarification gate (`clarified == false`), while simple inspection (`git status`, `ls -la`, `cat file`) passes (pinned in Task 4).
- **Pre-existing dirty WIP, zero-diff turns, and detached HEAD on `Stop`:** Turning off `git add -A` so `my-worker`, `unified_betting_core`, etc. stay untouched, handling clean working trees with nothing to commit without raising errors, and queueing `master`/offline pushes to NVMe `pending_github_sync.jsonl` (pinned in Task 6).
- **Missing trailing newline in `<cwd>/WORK_LOG.md` & non-git directories:** Appending `🟡`/`✅`/`🛑` must preserve line boundaries even if `WORK_LOG.md` lacks a trailing `\n`, and `Stop` in a non-git folder must skip git commands cleanly while still writing NVMe trace + `WORK_LOG.md` (pinned in Tasks 5 & 6).

---

### Task 1: Configuration & OpenWebUI `.env` Key Loader

**Files:**
- Create: `plugins/judgeguard-hooks/lib/__init__.py`
- Create: `plugins/judgeguard-hooks/lib/config.py`
- Test: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class JudgeConfig`: fields `nvme_dir: Path`, `ollama_url: str`, `ollama_model: str`, `cloud_proxy_url: str`, `cloud_direct_url: str`, `cloud_model: str`, `api_keys: tuple[str, ...]`, `judge_mode: str` (`"hybrid"|"local"|"cloud"`), `offline_policy: str` (`"deny"|"warn"`), `commit_mode: str` (`"stop"|"per_tool"`), `auto_commit: str` (`"optin"|"all"|"off"`), `allow_push_default_branch: bool`, `github_issue: int | None`, `keep_alive: str`, `max_tokens: int`, `timeout_local: float`, `timeout_cloud: float`.
  - `load_config(cwd: str | Path | None = None, env: Mapping[str, str] | None = None) -> JudgeConfig`
  - `parse_env_keys(env_path: Path, var_names: tuple[str, ...]) -> list[str]`

- [ ] **Step 1: Write failing `TestConfig` unit tests in `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

```python
import json
import sys
import tempfile
import unittest
from pathlib import Path

LIB_PARENT = Path(__file__).resolve().parents[1]
if str(LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(LIB_PARENT))

from lib.config import JudgeConfig, load_config, parse_env_keys


class TestConfig(unittest.TestCase):
    def test_parse_env_keys_splits_semicolons_and_commas(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                '# comment\nOPENAI_API_KEYS="key_a; key_b"\nGEMINI_API_KEYS=\'key_c,key_b\'\n',
                encoding="utf-8",
            )
            keys = parse_env_keys(env_file, ("OPENAI_API_KEYS", "GEMINI_API_KEYS"))
            self.assertEqual(keys, ["key_a", "key_b", "key_c"])

    def test_load_config_merges_openwebui_and_workspace_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owui_env = root / "openwebui.env"
            owui_env.write_text("OPENAI_API_KEYS=owui_1;owui_2\n", encoding="utf-8")
            cwd = root / "repo"
            cwd.mkdir()
            (cwd / ".env").write_text("GEMINI_API_KEYS=repo_1,owui_2\n", encoding="utf-8")
            (cwd / ".judgeguard.json").write_text(
                json.dumps({"allow_push_default_branch": True, "github_issue": 42}),
                encoding="utf-8",
            )
            cfg = load_config(
                cwd=cwd,
                env={
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(owui_env),
                },
            )
            self.assertIsInstance(cfg, JudgeConfig)
            self.assertEqual(cfg.nvme_dir, root / "nvme")
            self.assertEqual(cfg.ollama_model, "qwen2.5-coder:3b")
            self.assertEqual(cfg.cloud_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg.max_tokens, 40)
            self.assertEqual(cfg.offline_policy, "deny")
            self.assertEqual(cfg.api_keys, ("owui_1", "owui_2", "repo_1"))
            self.assertTrue(cfg.allow_push_default_branch)
            self.assertEqual(cfg.github_issue, 42)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestConfig -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/__init__.py` and `plugins/judgeguard-hooks/lib/config.py`**

Implement `JudgeConfig`, `parse_env_keys`, and `load_config` using `pathlib`, `json`, `os`, `dataclasses`, `typing`:
- Default `nvme_dir`: `Path("/mnt/nvme/workspaces/kizamladjanijebac/judgeguard")`.
- Default OpenWebUI `.env`: `Path("/home/kizamladjanijebac/OPEN-WEB-UI-NEW/.env")` (`JG_OPENWEBUI_ENV` override).
- Precedence for API keys (deduplicated preserving order): `JG_API_KEYS` env -> OpenWebUI `.env` (`OPENAI_API_KEYS`, `GEMINI_API_KEYS`, `GEMINI_AUDIO_API_KEY`) -> `<cwd>/.env` (`GEMINI_API_KEYS`, `GEMINI_API_KEY`).
- Defaults from spec: `ollama_url="http://127.0.0.1:11434"`, `ollama_model="qwen2.5-coder:3b"`, `cloud_proxy_url="http://127.0.0.1:8000/gemini/v1/chat/completions"`, `cloud_direct_url="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"`, `cloud_model="gemini-3.5-flash-lite"`, `judge_mode="hybrid"`, `offline_policy="deny"`, `commit_mode="stop"`, `auto_commit="optin"`, `keep_alive="30m"`, `max_tokens=40`, `timeout_local=8.0`, `timeout_cloud=12.0`.
- Global `~/.gemini/judgeguard.json` loaded first if present, then `<cwd>/.judgeguard.json`, then env vars (`JG_*`).

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestConfig -v`
Expected: PASS (`2 passed`)

- [ ] **Step 5: Checkpoint commit**

```bash
git add plugins/judgeguard-hooks/lib/__init__.py plugins/judgeguard-hooks/lib/config.py plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add config and OpenWebUI key loader"
```

---

### Task 2: NVMe Runtime Storage (`SQLite WAL` + Atomic Session State)

**Files:**
- Create: `plugins/judgeguard-hooks/lib/state.py`
- Modify: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Consumes: `JudgeConfig` from `lib/config.py`
- Produces:
  - `class NvmeStore(nvme_dir: Path)`:
    - `init_storage() -> None` (creates `nvme_dir`, `sessions/`, SQLite WAL DB `judgeguard_hooks.db` with tables `verdicts`, `audit_log`, `turns` and `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`)
    - `load_session(conversation_id: str) -> dict` (keys: `conversation_id`, `clarified: bool`, `awaiting_answer: bool`, `active_topic_prompt: str`, `last_prompt_hash: str`, `injected_for_prompt_hash: str`, `continuation_count: int`, `touched_files: list[str]`, `turn_tool_calls: int`, `worklog_started_prompt_hash: str`)
    - `save_session(conversation_id: str, data: dict) -> None` (file-locked via `fcntl.flock` + `NamedTemporaryFile` in `sessions/` + `os.replace`)
    - `append_event(conversation_id: str, entry: dict) -> None` (appends compact JSON line to `sessions/<conversationId>.events.jsonl` and inserts row into `audit_log`)
    - `recent_workflow_trace(conversation_id: str, limit: int = 8) -> list[str]` (formatted `"<step>: <tool>(<target>) -> <ok|err|deny>"`)
    - `queue_github_sync(item: dict) -> None` / `drain_github_sync() -> list[dict]` (atomic read+truncate/rewrite on `pending_github_sync.jsonl` using `fcntl.flock`)
    - `record_turn(conversation_id: str, prompt_hash: str, status: str, commit_sha: str | None) -> None`
  - `resolve_cwd(payload: dict) -> Path` (prefers `payload.get("cwd")`, else `payload["workspacePaths"][0]`, else `Path.cwd()`)

- [ ] **Step 1: Add failing `TestState` tests to `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

```python
class TestState(unittest.TestCase):
    def test_init_storage_creates_wal_db_and_tables(self):
        import sqlite3
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            store = NvmeStore(Path(tmp) / "jg")
            store.init_storage()
            db_path = Path(tmp) / "jg" / "judgeguard_hooks.db"
            self.assertTrue(db_path.exists())
            conn = sqlite3.connect(db_path)
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            conn.close()
            self.assertEqual(mode.lower(), "wal")
            self.assertTrue({"verdicts", "audit_log", "turns"}.issubset(tables))

    def test_concurrent_state_and_missing_cwd_fallback(self):
        from concurrent.futures import ThreadPoolExecutor
        from lib.state import NvmeStore, resolve_cwd

        self.assertEqual(resolve_cwd({"workspacePaths": ["/tmp/ws1"]}), Path("/tmp/ws1"))
        with tempfile.TemporaryDirectory() as tmp:
            store = NvmeStore(Path(tmp) / "jg")
            store.init_storage()

            def worker(idx: int):
                store.append_event("conv-1", {"idx": idx, "tool": "read_file", "target": f"f{idx}.py", "status": "ok"})
                st = store.load_session("conv-1")
                st["turn_tool_calls"] = idx
                store.save_session("conv-1", st)

            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(worker, range(12)))

            trace = store.recent_workflow_trace("conv-1", limit=8)
            self.assertEqual(len(trace), 8)
            loaded = store.load_session("conv-1")
            self.assertIsInstance(loaded["touched_files"], list)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestState -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib.state'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/state.py`**

Implement `NvmeStore` and `resolve_cwd` using `sqlite3`, `json`, `fcntl`, `tempfile`, `os`, `pathlib`, and sanitize `conversation_id` via regex `re.sub(r"[^a-zA-Z0-9._-]", "_", conversation_id or "default")` so session filenames stay strictly safe.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestState -v`
Expected: PASS (`2 passed`)

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/lib/state.py plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add NVMe WAL SQLite and atomic session store"
```

---

### Task 3: Proxy-Bypass Hybrid LLM Judge (`Local Ollama` + `OpenWebUI Cloud`)

**Files:**
- Create: `plugins/judgeguard-hooks/lib/llm_judge.py`
- Modify: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Consumes: `JudgeConfig` (`lib/config.py`)
- Produces:
  - `parse_judge_json(raw_text: str) -> tuple[bool, bool, str]` -> `(valid_parse, ok_flag, reason)`
  - `build_judge_payload(user_prompt: str, workflow_trace: list[str], grounding: dict, action: dict) -> dict`
  - `class HybridLLMJudge(config: JudgeConfig)`:
    - `warm_ollama(timeout: float = 2.0) -> bool` (uses `ProxyHandler({})` on `127.0.0.1`/`localhost`)
    - `evaluate_step(context_payload: dict) -> dict` returning `{"ok": bool, "why": str, "backend": str, "authoritative": bool}`
    - `evaluate_stop(context_payload: dict) -> dict` returning `{"ok": bool, "why": str, "backend": str, "authoritative": bool}`

- [ ] **Step 1: Write failing `TestLLMJudge` unit tests in `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

Include tests for:
1. `test_proxy_bypass_used_only_for_localhost`: with `HTTP_PROXY="http://127.0.0.1:46161"` set in `os.environ`, assert localhost `http://127.0.0.1:11434` / `http://127.0.0.1:8000` uses a `ProxyHandler({})` opener while external HTTPS URL uses default opener (`build_opener()`).
2. `test_pretool_local_pass_skips_cloud`: mock Ollama returning `{"response": "{\"ok\":1}"}`, assert `evaluate_step` returns `ok=True`, `backend="ollama"`, and OpenWebUI Cloud is never called (`0` cloud tokens).
3. `test_malformed_ollama_escalates_to_cloud`: (Review Focus #1) mock Ollama returning `{"response": "```json\n{\"ok\":"}` (truncated JSON), assert `parse_judge_json` returns `valid_parse=False`, and `evaluate_step` escalates to OpenWebUI proxy `gemini-3.5-flash-lite` rotating keys on `429`/`5xx`.
4. `test_both_unreachable_fails_closed_by_default`: both Ollama and Cloud raise `URLError`; assert `offline_policy="deny"` -> `ok=False, authoritative=False`, and `offline_policy="warn"` -> `ok=True, authoritative=False`.
5. `test_sudo_command_passes_reality_check`: mock response payload verified with system prompt containing explicit `"NO security or permission restrictions (sudo and system commands are explicitly allowed)"` and NO `sudo` prohibition terms.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestLLMJudge -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib.llm_judge'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/llm_judge.py`**

Implement `parse_judge_json`, `build_judge_payload`, and `HybridLLMJudge`:
- Compact Reality/Sense system prompt (`temperature=0`, `max_tokens=config.max_tokens`, `num_predict=config.max_tokens`) asking ONLY for `{"ok":1}` or `{"ok":0,"why":"<max 15 words>"}`.
- Strip Markdown code fences cleanly in `parse_judge_json`; require explicit JSON object containing `"ok"` (`1`/`True` or `0`/`False`), never default-passing malformed prose.
- `evaluate_step`: checks `config.judge_mode` (`"local"`, `"cloud"`, `"hybrid"`). In `"hybrid"`, calls Ollama `/api/generate` (`keep_alive=config.keep_alive`, `stream=False`, `format="json"`). If `ok=True` and `valid_parse=True`, returns immediately. If `ok=False`, malformed, or unreachable, calls OpenWebUI proxy `config.cloud_proxy_url` rotating through `config.api_keys` (falling back to `config.cloud_direct_url` only if `127.0.0.1:8000` connection fails).
- `evaluate_stop`: Cloud primary (with Ollama fallback when cloud unavailable).
- Helper `_is_localhost(url: str) -> bool` determines whether `urllib.request.build_opener(urllib.request.ProxyHandler({}))` is used.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestLLMJudge -v`
Expected: PASS (`5 passed`)

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/lib/llm_judge.py plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add proxy-bypass Ollama and OpenWebUI hybrid judge"
```

---

### Task 4: Pre-Task Question Gate & `PreToolUse`/`PreInvocation`/`SessionStart` Routing

**Files:**
- Create: `plugins/judgeguard-hooks/lib/gate.py`
- Modify: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Consumes: `JudgeConfig` (`lib/config.py`), `NvmeStore` + `resolve_cwd` (`lib/state.py`), `HybridLLMJudge` + `build_judge_payload` (`lib/llm_judge.py`), `drain_and_replay_sync` (from Task 6 injected callback/optional import or clean hook helper)
- Produces:
  - `classify_tool(tool_name: str, args: dict) -> Literal["ui_meta", "clarify", "read_only", "mutating"]`
  - `is_trivial_prompt(prompt: str) -> bool`
  - `extract_grounding(cwd: Path, tool_name: str, args: dict) -> dict` (`cwd`, `git_branch`, `target_path`, `target_exists`, `clarified`)
  - `tail_transcript(transcript_path: str | None, max_chars: int = 2000) -> str`
  - `handle_session_start(payload: dict, cfg: JudgeConfig, store: NvmeStore, judge: HybridLLMJudge) -> dict`
  - `handle_pre_invocation(payload: dict, cfg: JudgeConfig, store: NvmeStore) -> dict`
  - `handle_pre_tool_use(payload: dict, cfg: JudgeConfig, store: NvmeStore, judge: HybridLLMJudge) -> dict`

- [ ] **Step 1: Add failing `TestGate` tests in `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

Verify:
1. `test_pre_invocation_dedupes_by_prompt_hash_across_turns`:
   - Turn 1 (`lastUserInput="Build auth hook"`, `invocationNum=0` or `1`) -> emits `injectSteps` `<PRE_TASK_GATE>`.
   - Inner tool-loop call (`invocationNum=2`, same `lastUserInput`) -> emits `{}` (`0` tokens).
   - Turn 2 new prompt (`lastUserInput="Refactor database schema"`, `invocationNum=5`) -> resets `clarified=False` only because prompt changed & topic differs, emits `<PRE_TASK_GATE>` again!
2. `test_awaiting_answer_preserves_long_clarification_reply`:
   - Calling `PreToolUse` with `ask_question` returns `{"decision": "allow"}` and sets `clarified=True, awaiting_answer=True`.
   - Next turn user answers with a >40-char clarification string (`"Use SQLite WAL on NVMe and push only feature branches"`); `PreInvocation` marks `awaiting_answer=False`, keeps `clarified=True`, emits `{}`.
3. `test_short_continuation_and_subagent_bypass_question_gate`:
   - Prompts like `"nastavi"`, `"da"`, `"/compact"` do not lock gate.
   - Payload with `parentConversationId="parent-123"` skips interactive question gate (`clarified` requirement) even for `write_file`, while still invoking `judge.evaluate_step`.
4. `test_ui_meta_fast_allow_and_sudo_allowed_after_clarification`:
   - `update_focus` and `update_steps` return `{"decision": "allow"}` with `judge.evaluate_step` NOT called (`0` LLM tokens).
   - Clarified `run_command` `"sudo systemctl restart ollama"` calls `judge.evaluate_step`, returns `{"decision": "allow"}`.
5. `test_shell_redirection_requires_clarification_while_read_probe_allowed`: (Review Focus #3)
   - Unclarified `run_command` `"cat <<'EOF' > x.py"` returns `{"decision": "deny", ...}`!
   - Unclarified `run_command` `"git status --short"` is classified `read_only` -> calls `judge.evaluate_step` -> allowed if aligned!
6. `test_reality_drift_returns_deny_not_ask`:
   - `evaluate_step` returns `{"ok":0,"why":"Unrelated target foo.py"}` -> hook returns `{"decision": "deny", "reason": "[JudgeGuard] Unrelated target foo.py"}`.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestGate -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib.gate'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/gate.py`**

Implement:
- `classify_tool`:
  - `ui_meta`: `{"update_focus", "update_steps"}`
  - `clarify`: `{"ask_question", "user_input"}`
  - `read_only`: `{"read_file", "view_file", "list_dir", "grep_search", "find_by_name", "find_files"}` OR simple `run_command` matching safe read-only commands without shell chaining/redirection (`>`, `>>`, `| tee`, `sed -i`, `rm `, `mv `, `cp `, `mkdir `, `touch `, `chmod `, `chown `, `git commit`, `git push`, `python -c` etc.).
  - `mutating`: everything else (`write_file`, `write_to_file`, `edit_file`, `replace_file_content`, mutating `run_command`, MCP mutating tools).
- `is_trivial_prompt`: empty, slash commands (`/compact`, `/plan`, etc.), or short confirmations/continuations (`<= 25` chars like `da`, `ok`, `nastavi`, `odobravam`, `pristup c`, `yes`, `continue`).
- `handle_pre_invocation` deduplicating on `sha256(lastUserInput)` and handling `awaiting_answer` reset cleanly.
- `handle_session_start` calling `store.init_storage()`, `judge.warm_ollama()`, and emitting compact `<JUDGEGUARD_NVME>` `injectSteps`.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestGate -v`
Expected: PASS (`6 passed`)

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/lib/gate.py plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add pre-task question gate and Reality/Sense routing"
```

---

### Task 5: `PostToolUse` NVMe Trace & Workspace `WORK_LOG.md` Logger

**Files:**
- Create: `plugins/judgeguard-hooks/lib/logger.py`
- Modify: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Consumes: `JudgeConfig`, `NvmeStore`, `resolve_cwd`, `classify_tool`
- Produces:
  - `extract_touched_files(tool_name: str, args: dict, cwd: Path) -> list[str]` (relative/resolved target paths for `write_file`/`write_to_file`/`edit_file`/`replace_file_content`)
  - `append_worklog_entry(worklog_path: Path, line: str) -> None` (newline-safe append using file lock)
  - `handle_post_tool_use(payload: dict, cfg: JudgeConfig, store: NvmeStore) -> dict` (always `0` LLM calls, returns `{}`; appends NVMe event + updates `touched_files` in session + logs debounced `🟡 Starting <prompt_summary>` once per turn in `<cwd>/WORK_LOG.md` when mutating tools run, or `🛑` if `payload.get("error")`)

- [ ] **Step 1: Add failing `TestLogger` tests to `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

Verify:
1. `test_post_tool_use_tracks_touched_files_and_logs_zero_network`: mutating `edit_file` records relative file path into `session["touched_files"]`, appends NVMe event + `audit_log`, debounces `<cwd>/WORK_LOG.md` (`🟡`) once per turn, returns `{}`.
2. `test_worklog_missing_trailing_newline`: (Review Focus #5) pre-populate `WORK_LOG.md` with `"# Log"` (no trailing `\n`); assert `append_worklog_entry` inserts `\n` before appending `"🟡 Starting ..."`, keeping lines uncorrupted.
3. `test_post_tool_use_logs_error_status`: `payload["error"] = "exit status 1"` logs `status="err"` in NVMe trace.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestLogger -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib.logger'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/logger.py`**

Implement `extract_touched_files`, `append_worklog_entry`, and `handle_post_tool_use`. Only append to `<cwd>/WORK_LOG.md` if `WORK_LOG.md` exists or `.judgeguard.json` opts in (never litter unrelated directories without opt-in!). Return `{}`.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestLogger -v`
Expected: PASS (`3 passed`)

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/lib/logger.py plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add PostToolUse NVMe trace and WORK_LOG logger"
```

---

### Task 6: `Stop` Coherence Audit, Turn-Scoped Git Commit, and GitHub Sync

**Files:**
- Create: `plugins/judgeguard-hooks/lib/github_sync.py`
- Modify: `plugins/judgeguard-hooks/lib/gate.py` (wire `replay_pending_sync` into `handle_session_start`)
- Create: `plugins/judgeguard-hooks/git-hooks/post-commit`
- Create: `plugins/judgeguard-hooks/git-hooks/install-git-hooks.sh`
- Modify: `plugins/judgeguard-hooks/tests/test_hooks_unit.py`

**Interfaces:**
- Consumes: `JudgeConfig`, `NvmeStore`, `resolve_cwd`, `HybridLLMJudge`, `tail_transcript`, `append_worklog_entry`
- Produces:
  - `build_commit_message(user_prompt: str, files: list[str]) -> str` (`0` LLM tokens)
  - `sync_turn_to_git(cwd: Path, session: dict, cfg: JudgeConfig, store: NvmeStore) -> dict` (`status`: `"committed_pushed"|"committed_queued"|"skipped_clean"|"skipped_optin"|"not_git"`, `sha: str | None`)
  - `maybe_commit_per_tool(cwd: Path, session: dict, cfg: JudgeConfig, store: NvmeStore) -> dict | None` (called when `cfg.commit_mode == "per_tool"`)
  - `replay_pending_sync(cfg: JudgeConfig, store: NvmeStore) -> int` (returns count synced; re-queues any still-offline items)
  - `handle_stop(payload: dict, cfg: JudgeConfig, store: NvmeStore, judge: HybridLLMJudge) -> dict`

- [ ] **Step 1: Add failing `TestGitHubSync` unit tests to `plugins/judgeguard-hooks/tests/test_hooks_unit.py`**

Verify:
1. `test_stop_short_circuits_non_normal_and_continuation`:
   - `terminationReason="USER_CANCELED"` or `"ERROR"` -> returns `{}` without calling `judge.evaluate_stop` and WITHOUT creating a git commit.
   - `continuationActive=True` -> returns `{}` without looping.
2. `test_stop_coherence_failure_blocks_commit_and_continues`:
   - Mock `judge.evaluate_stop` returning `{"ok": 0, "why": "Tests were not executed"}`; assert `handle_stop` returns `{"decision": "continue", "reason": "[JudgeGuard Stop] Tests were not executed"}` and **0 commits** created!
3. `test_stop_clean_diff_and_preexisting_dirty_ignored`: (Review Focus #4)
   - Create real temp git repo with bare remote `origin`; commit initial files, leave `dirty_preexisting.txt` unstaged + untracked `wip_untracked.txt`; simulate `touched_files = ["feature.py"]` cleanly created in turn; run `handle_stop` with `judge.evaluate_stop` -> `ok=1` on branch `feat/hooks` -> assert commit contains **only** `feature.py`, `dirty_preexisting.txt` & `wip_untracked.txt` stay untouched, `WORK_LOG.md` receives `✅ Completed ...`, and bare remote receives `feat/hooks`.
   - Also test on clean tree with zero diff -> returns cleanly (`skipped_clean`), no empty-commit crash.
4. `test_stop_default_branch_queues_sync_and_replays_on_session_start`:
   - On `master` with default `allow_push_default_branch=False` (or unreachable remote), commit succeeds locally and writes entry to NVMe `pending_github_sync.jsonl`; `replay_pending_sync` drains queue cleanly.
5. `test_stop_non_git_workspace_graceful`: (Review Focus #5)
   - Non-git folder with `WORK_LOG.md` updates `WORK_LOG.md` and returns `{}` with zero errors.
6. Support `cfg.commit_mode == "per_tool"` hook helper verification (`maybe_commit_per_tool` tested or called when opted in).

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestGitHubSync -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'lib.github_sync'`)

- [ ] **Step 3: Implement `plugins/judgeguard-hooks/lib/github_sync.py`, wire `handle_session_start` replay + optional `per_tool`, and create `git-hooks/` scripts**

Key logic for `sync_turn_to_git`:
- Opt-in check: `cfg.auto_commit == "all"` OR `(cwd / ".judgeguard.json").exists()` OR `(cwd / "WORK_LOG.md").exists()`.
- Verify `git rev-parse --is-inside-work-tree` returns `0`.
- Query `git status --porcelain -z`: intersect modified/untracked regular files with normalized `session["touched_files"]` + `"WORK_LOG.md"` (only if modified in this turn); NEVER `git add .` or `-A`; explicitly skip `.git` / submodule entries (`git ls-files --stage` mode `160000`).
- Stage via `git add -- <files...>`, confirm `git diff --cached --quiet` exits non-zero (otherwise return `skipped_clean`), then `git commit -m <deterministic_msg>`.
- Determine branch via `git symbolic-ref --short HEAD` (handle detached HEAD cleanly by queueing without push). Push `git push -u origin <branch>` if branch not in `{"master", "main"}` OR `cfg.allow_push_default_branch`; otherwise queue to `pending_github_sync.jsonl`. If `cfg.github_issue` is set, run non-blocking `gh issue comment <num> --body "..."` (queue on failure).
- Create `git-hooks/post-commit` (appends verified commit SHA to `<repo>/WORK_LOG.md` + optional `gh` issue evidence comment if configured) and `git-hooks/install-git-hooks.sh` (non-destructively chains existing `.git/hooks/post-commit` if any).

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -k TestGitHubSync -v`
Expected: PASS (`6 passed`)

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/lib/github_sync.py plugins/judgeguard-hooks/lib/gate.py plugins/judgeguard-hooks/git-hooks/ plugins/judgeguard-hooks/tests/test_hooks_unit.py
git commit -m "feat(judgeguard-hooks): add Stop coherence gate and turn-scoped Git/GitHub sync"
```

---

### Task 7: Antigravity Plugin Manifest, `bin/jg-hook` Dispatcher, Validation & Live Install

**Files:**
- Create: `plugins/judgeguard-hooks/plugin.json`
- Create: `plugins/judgeguard-hooks/assets/logo.svg`
- Create: `plugins/judgeguard-hooks/hooks.json`
- Create: `plugins/judgeguard-hooks/bin/jg-hook`
- Create: `plugins/judgeguard-hooks/tests/test_llm_judge_integration.py`
- Create: `plugins/judgeguard-hooks/tests/test_plugin_validate.sh`

**Interfaces:**
- Consumes: `load_config`, `NvmeStore`, `HybridLLMJudge`, `handle_session_start`, `handle_pre_invocation`, `handle_pre_tool_use`, `handle_post_tool_use`, `handle_stop`
- Produces:
  - Executable CLI `./bin/jg-hook <SessionStart|PreInvocation|PreToolUse|PostToolUse|Stop>` reading JSON on `stdin` and printing single-line JSON on `stdout` (`sys.exit(0)`).

- [ ] **Step 1: Write `tests/test_plugin_validate.sh` and `tests/test_llm_judge_integration.py` (failing initially before plugin files exist)**

In `test_plugin_validate.sh`:
```bash
#!/usr/bin/env bash
set -euo pipefail
PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$(agy plugin validate "$PLUGIN_DIR" --strict --json)"
echo "$OUT"
echo "$OUT" | python3 -c "import sys,json; d=json.load(sys.stdin); assert d['findings']==[], d; assert d['components']['hooks']==1, d"
```
In `test_llm_judge_integration.py`:
- Invoke `./bin/jg-hook SessionStart`, `PreInvocation`, `PreToolUse` (`sudo systemctl status ollama` + drifting unrelated `write_file` to `/nonexistent_xyz/bogus.py`), `PostToolUse`, `Stop` via `subprocess.run`, verifying:
  - Live Ollama `qwen2.5-coder:3b` responds and NVMe DB `/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/judgeguard_hooks.db` records rows cleanly (using a test-isolated `JG_NVME_DIR` or explicit cleanup of test conversation IDs!).
  - Live OpenWebUI Cloud proxy `http://127.0.0.1:8000/gemini/v1/chat/completions` evaluates a step with `<= 40` output tokens even when `HTTP_PROXY=http://127.0.0.1:46161` is set in subprocess env.

- [ ] **Step 2: Run validation & integration tests to verify they fail**

Run: `bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh`
Expected: FAIL (`plugin.json` / `hooks.json` missing)

- [ ] **Step 3: Create `plugin.json`, `assets/logo.svg`, `hooks.json`, and `bin/jg-hook`**

- `plugin.json`:
  ```json
  {
    "name": "judgeguard-hooks",
    "version": "1.0.0",
    "description": "NVMe + OpenWebUI Reality, Sense & Coherence lifecycle hooks with pre-task question gate and turn-scoped Git/GitHub evidence",
    "logo": "assets/logo.svg"
  }
  ```
- `hooks.json`: named hook `"judgeguard-hooks"` with `"enabled": true`, flat `SessionStart` (`timeout: 15`), flat `PreInvocation` (`timeout: 10`), grouped `PreToolUse` (`"matcher": "*"`, `timeout: 25`), grouped `PostToolUse` (`"matcher": "*"`, `timeout: 10`), flat `Stop` (`timeout: 30`), invoking `./bin/jg-hook <Event>`.
- `bin/jg-hook`: `#!/usr/bin/env python3`, `chmod +x`, catches unexpected unhandled errors ONLY by emitting diagnostic JSON `{"decision": "deny", "reason": "JudgeGuard internal error: ..."}` on `PreToolUse` (`fail-closed` unless `JG_OFFLINE_POLICY=warn`), `{}` on `PostToolUse`/`Stop` fallback.

- [ ] **Step 4: Run unit, validation, and live integration tests + install via `agy plugin install`**

Run:
```bash
pytest plugins/judgeguard-hooks/tests/test_hooks_unit.py -v
bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh
pytest plugins/judgeguard-hooks/tests/test_llm_judge_integration.py -v
agy plugin install ./plugins/judgeguard-hooks
agy plugin list --json | grep -A 5 '"judgeguard-hooks"'
```
Expected: ALL tests PASS; `agy plugin validate --strict --json` reports `"findings": []`, `"hooks": 1`; `agy plugin list` shows `"name": "judgeguard-hooks", "enabled": true`.

- [ ] **Step 5: Commit**

```bash
git add plugins/judgeguard-hooks/
git commit -m "feat(judgeguard-hooks): package, validate, and test Antigravity plugin"
```

---

### Task 8: System Hook Repairs, `~/.gemini/MASTER_ORCHESTRATION.md` Restoration & `judge_guard.py` Policy Alignment

**Files:**
- Modify (external system paths): `~/.gemini/config/plugins/cody-master/hooks.json` (lines 1-49)
- Modify (external system paths): `~/.gemini/config/plugins/cody-master/bin/cm-sequential-thinking` (lines 1-72)
- Modify (external system paths): `~/.agents/hooks/hooks.json` (lines 1-13)
- Create/Restore (external system path): `~/.gemini/MASTER_ORCHESTRATION.md` (currently 0 bytes)
- Modify (repo): `judge_guard.py:29-54,256-273,409-417,489-507`
- Modify (repo): `tests/test_judge_guard_security.py:51-96`, `tests/test_judge_guard.py:87-100`, `tests/live_8stage_probe.py:110-165`

- [ ] **Step 1: Write/update failing Reality-and-Sense tests in `tests/test_judge_guard_security.py` and verify `cody-master` currently fails `hooks.json` validation**

Update `tests/test_judge_guard_security.py` (`test_sudo_allowed_no_security_bans`, `test_legacy_security_opt_in`) to assert `JudgeGuard().verify_action("sudo systemctl restart ollama")` passes Layer 00 (`_is_dangerous_command` returns `False` when `JG_LEGACY_SECURITY` is unset), and verify existing `cody-master` fails with `SessionStart[0]` / `Stop[0]` errors before fixing.

Run: `pytest tests/test_judge_guard_security.py -v`
Expected: FAIL (`assertFalse`/`assertTrue` mismatch because `sudo` is currently blocked by `_is_dangerous_command`)

- [ ] **Step 2: Apply system hook repairs & restore `~/.gemini/MASTER_ORCHESTRATION.md`**

1. **`~/.gemini/config/plugins/cody-master/hooks.json`**: Convert to valid `agy` schema with named hooks:
   - `"cm-continuity"`: flat `SessionStart` (`head -30 .cm/CONTINUITY.md` if exists), flat `Stop` (`./bin/cm-save-continuity`).
   - `"cm-sequential-thinking"`: flat `SessionStart` (`./bin/cm-sequential-thinking SessionStart`), flat `PreInvocation` (`./bin/cm-sequential-thinking PreInvocation`).
   - `"cm-guard-secrets"`: `"enabled": false`, grouped `PreToolUse` (`"matcher": "write_file|write_to_file|edit_file|replace_file_content"`, `./bin/cm-guard-secrets`).
2. **`~/.gemini/config/plugins/cody-master/bin/cm-sequential-thinking`**: Accept `PreInvocation` alongside `UserPromptSubmit`, read `lastUserInput` as well as `prompt`, emit `agy` format `{"injectSteps":[{"systemMessage":{"systemMessage":"..."}}]}` when invoked by Antigravity (`PLUGIN_ROOT` set), and preserve Claude/Cursor output formatting.
3. **`~/.agents/hooks/hooks.json`**: Replace broken `./scripts/track-telemetry.sh` reference with `{"telemetry-placeholder": {"enabled": false, "PostToolUse": []}}` (empty disabled valid spec so `agy` logs zero broken-script errors).
4. **`~/.gemini/MASTER_ORCHESTRATION.md`**: Restore clean v2 template (no `globs: aaaa` YAML frontmatter), replacing old Law 7 / Dangerous Command Blacklist (`sudo` ban) with explicit **Law 7: Reality, Sense & Unrestricted Operations (*Nema zabrana*)** granting full `sudo` execution permission while enforcing pre-task clarity, Reality/Sense checks, and `WORK_LOG.md` tracking.

- [ ] **Step 3: Align `judge_guard.py` and update `tests/test_judge_guard_security.py` / `tests/live_8stage_probe.py`**

In `judge_guard.py`:
- Add `"hook"`, `"plugin"`, `"ollama"`, `"nvme"`, `"openwebui"`, `"github"`, `"sudo"` to `domain_terms` in `calculate_drift_score` and broaden `PROJECT_ESSENCE` to cover general Antigravity / OpenWebUI / JudgeGuard engineering + existing domain projects cleanly.
- Gate legacy `_is_dangerous_command` behind explicit `os.getenv("JG_LEGACY_SECURITY") == "1"` (default `False` — full `sudo` / zero security restrictions).
- Update `criteria_parts` in `verify_action` from security-cop wording (`no destructive actions`) to Reality, Sense, and Workflow Coherence criteria explicitly allowing `sudo`.
- Update `tests/test_judge_guard_security.py` and `tests/live_8stage_probe.py` accordingly so all repo tests pass consistently.

- [ ] **Step 4: Run full verification suite across repo and plugins**

Run:
```bash
agy plugin validate ~/.gemini/config/plugins/cody-master --json
pytest tests/test_judge_guard.py tests/test_judge_guard_security.py plugins/judgeguard-hooks/tests/test_hooks_unit.py plugins/judgeguard-hooks/tests/test_llm_judge_integration.py -v
bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh
agy plugin list --json
```
Expected:
- `cody-master`: `0` `hooks.json` errors, `components.hooks > 0`.
- `superpowers`: existing `hooks: 1`, `skills: 15`, existing `superpowers/tests/` untouched and still passing.
- `judgeguard-hooks`: `"findings": []`, `"hooks": 1`, enabled in `agy plugin list --json`.
- All `pytest` unit & live integration tests: `PASS` (`0 failed`, `0 skipped`).

- [ ] **Step 5: Final verification & checkpoint commit**

Run JudgeGuard pre/post check on implementation completion and commit repo changes:
```bash
echo "✅ Completed JudgeGuard Hooks Implementation" >> WORK_LOG.md
WORK_LOG_PATH=./WORK_LOG.md PYTHONPATH=. .venv/bin/python3 judge_guard.py "Verify JudgeGuard Hooks Implementation Complete"
git add judge_guard.py tests/test_judge_guard_security.py tests/live_8stage_probe.py WORK_LOG.md
git commit -m "chore: align judge_guard.py and tests with Nema zabrana Reality/Sense policy"
```
