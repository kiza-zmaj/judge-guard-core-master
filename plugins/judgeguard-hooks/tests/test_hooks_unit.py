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
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(owui_env),
                },
            )
            self.assertIsInstance(cfg, JudgeConfig)
            self.assertEqual(cfg.nvme_dir, root / "nvme")
            self.assertEqual(cfg.ollama_model, "qwen2.5-coder:1.5b")
            self.assertEqual(cfg.timeout_local, 10.0)
            self.assertEqual(cfg.cloud_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg.max_tokens, 40)
            self.assertEqual(cfg.offline_policy, "deny")
            self.assertEqual(cfg.api_keys, ("owui_1", "owui_2", "repo_1"))
            self.assertTrue(cfg.allow_push_default_branch)
            self.assertEqual(cfg.github_issue, 42)

    def test_load_config_prefers_global_judgeguard_json_api_keys_before_openwebui(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".gemini").mkdir(parents=True)
            (home / ".gemini" / "judgeguard.json").write_text(
                json.dumps({"api_keys": ["global_k1", "global_k2"], "ollama_model": "qwen2.5-coder:1.5b"}),
                encoding="utf-8",
            )
            owui_env = root / "openwebui.env"
            owui_env.write_text("OPENAI_API_KEYS=owui_429\nGEMINI_AUDIO_API_KEY=owui_401\n", encoding="utf-8")
            other_repo = root / "other_project"
            other_repo.mkdir()
            cfg = load_config(
                cwd=other_repo,
                env={"HOME": str(home), "JG_NVME_DIR": str(root / "nvme"), "JG_OPENWEBUI_ENV": str(owui_env)},
            )
            self.assertEqual(cfg.api_keys, ("global_k1", "global_k2", "owui_429", "owui_401"))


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

    def test_github_queue_drain_and_record_turn(self):
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            store = NvmeStore(Path(tmp) / "jg")
            store.init_storage()
            store.queue_github_sync({"repo": "/tmp/r", "branch": "feat/x", "sha": "abc1234"})
            store.queue_github_sync({"repo": "/tmp/r", "branch": "feat/y", "sha": "def5678"})
            drained = store.drain_github_sync()
            self.assertEqual(len(drained), 2)
            self.assertEqual(drained[0]["sha"], "abc1234")
            self.assertEqual(store.drain_github_sync(), [])
            store.record_turn("conv-1", "hash123", "committed_pushed", "abc1234")


class TestLLMJudge(unittest.TestCase):
    def test_proxy_bypass_used_only_for_localhost(self):
        import os
        import threading
        import urllib.request
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, _build_opener, build_judge_payload

        received = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                received.append(self.path)
                body = json.dumps({"response": '{"ok":1}'}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = load_config(
                    cwd=tmp,
                    env={
                        "JG_NVME_DIR": tmp,
                        "JG_OLLAMA_URL": f"http://127.0.0.1:{srv.server_address[1]}",
                    },
                )
                judge = HybridLLMJudge(cfg)
                with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:46161", "HTTPS_PROXY": "http://127.0.0.1:46161"}):
                    res = judge.evaluate_step(build_judge_payload("Check service", [], {}, {"tool": "run_command", "summary": "ls"}))
                self.assertTrue(res["ok"])
                self.assertEqual(received, ["/api/generate"])
                ext_opener = _build_opener("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
                proxy_handlers = [h for h in ext_opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
                self.assertTrue(proxy_handlers and proxy_handlers[0].proxies != {})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_pretool_local_pass_skips_cloud(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_API_KEYS": "k1"})
            judge = HybridLLMJudge(cfg)
            calls = []

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                calls.append(url)
                return 200, {"response": '{"ok":1}'}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_step(build_judge_payload("Inspect config", [], {}, {"tool": "read_file", "summary": "config.py"}))
            self.assertEqual(len(calls), 1)
            self.assertIn("11434", calls[0])
            self.assertEqual(res, {"ok": True, "why": "", "backend": "ollama", "authoritative": True})

    def test_malformed_ollama_escalates_to_cloud(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload, parse_judge_json

        valid, ok_flag, _ = parse_judge_json('```json\n{"ok":')
        self.assertFalse(valid)
        self.assertFalse(ok_flag)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_API_KEYS": "bad_k;good_k"})
            judge = HybridLLMJudge(cfg)
            calls = []

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                calls.append((url, headers.get("Authorization", "")))
                if "11434" in url:
                    return 200, {"response": '```json\n{"ok":'}
                if headers.get("Authorization") == "Bearer bad_k":
                    return 429, {"error": "quota"}
                return 200, {"choices": [{"message": {"content": '{"ok":0,"why":"Target path missing"}'}}]}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_step(build_judge_payload("Edit auth", [], {}, {"tool": "edit_file", "summary": "ghost.py"}))
            self.assertEqual(len(calls), 3)
            self.assertEqual(res, {"ok": False, "why": "Target path missing", "backend": "cloud", "authoritative": True})

    def test_both_unreachable_fails_closed_by_default(self):
        import urllib.error
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg_deny = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_API_KEYS": "k1", "JG_OFFLINE_POLICY": "deny"})
            cfg_warn = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_API_KEYS": "k1", "JG_OFFLINE_POLICY": "warn"})
            for cfg, expected_ok in ((cfg_deny, False), (cfg_warn, True)):
                judge = HybridLLMJudge(cfg)
                with patch.object(judge, "_post_json", side_effect=urllib.error.URLError("down")):
                    res = judge.evaluate_step(build_judge_payload("Run test", [], {}, {"tool": "run_command", "summary": "pytest"}))
                self.assertEqual(res["ok"], expected_ok)
                self.assertFalse(res["authoritative"])

    def test_sudo_command_passes_reality_check(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_API_KEYS": "k1"})
            judge = HybridLLMJudge(cfg)
            captured = {}

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                captured.update(body)
                return 200, {"response": '{"ok":1}'}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_step(build_judge_payload("Restart ollama service", [], {}, {"tool": "run_command", "summary": "sudo systemctl restart ollama"}))
            self.assertTrue(res["ok"])
            self.assertIn("NO security or permission restrictions", captured["system"])
            self.assertIn("sudo and system commands are explicitly allowed", captured["system"])

    def test_ollama_calls_include_consistent_num_ctx(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"HOME": tmp, "JG_NVME_DIR": tmp, "JG_API_KEYS": "k1"})
            judge = HybridLLMJudge(cfg)
            payloads = []

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                payloads.append(body)
                return 200, {"response": '{"ok":1}'}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                self.assertTrue(judge.warm_ollama())
                judge.evaluate_step(build_judge_payload("Inspect", [], {}, {"tool": "read_file", "summary": "a.py"}))
            self.assertEqual(payloads[0]["options"].get("num_ctx"), 2048)
            self.assertEqual(payloads[1]["options"].get("num_ctx"), 2048)
            self.assertGreaterEqual(payloads[1]["options"].get("num_predict", 0), 64)


class TestGate(unittest.TestCase):
    def _setup_env(self, tmp: str):
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir(exist_ok=True)
        cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
        store = NvmeStore(cfg.nvme_dir)
        store.init_storage()
        judge = HybridLLMJudge(cfg)
        return repo, cfg, store, judge

    def test_pre_invocation_dedupes_by_prompt_hash_across_turns(self):
        from lib.gate import handle_pre_invocation

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, _ = self._setup_env(tmp)
            p1 = {
                "conversationId": "c1",
                "cwd": str(repo),
                "lastUserInput": "Build a custom authentication hook plugin for Antigravity",
                "invocationNum": 1,
            }
            r1 = handle_pre_invocation(p1, cfg, store)
            self.assertIn("injectSteps", r1)
            self.assertIn("<PRE_TASK_GATE>", r1["injectSteps"][0]["systemMessage"]["systemMessage"])

            r1_inner = handle_pre_invocation({**p1, "invocationNum": 2}, cfg, store)
            self.assertEqual(r1_inner, {})

            st = store.load_session("c1")
            st["clarified"] = True
            store.save_session("c1", st)

            p2 = {**p1, "invocationNum": 5, "lastUserInput": "Refactor the billing database schema and add migrations"}
            r2 = handle_pre_invocation(p2, cfg, store)
            self.assertIn("injectSteps", r2)
            self.assertFalse(store.load_session("c1")["clarified"])

    def test_awaiting_answer_preserves_long_clarification_reply(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            handle_pre_invocation(
                {"conversationId": "c2", "cwd": str(repo), "lastUserInput": "Configure JudgeGuard storage hooks", "invocationNum": 1},
                cfg,
                store,
            )
            ask_res = handle_pre_tool_use(
                {
                    "conversationId": "c2",
                    "cwd": str(repo),
                    "lastUserInput": "Configure JudgeGuard storage hooks",
                    "toolCall": {"name": "ask_question", "args": {"questions": []}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(ask_res, {"decision": "allow"})
            self.assertTrue(store.load_session("c2")["awaiting_answer"])

            reply_inv = handle_pre_invocation(
                {
                    "conversationId": "c2",
                    "cwd": str(repo),
                    "lastUserInput": "Use SQLite WAL on NVMe and push only feature branches",
                    "invocationNum": 3,
                },
                cfg,
                store,
            )
            self.assertEqual(reply_inv, {})
            st = store.load_session("c2")
            self.assertTrue(st["clarified"])
            self.assertFalse(st["awaiting_answer"])

            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}):
                write_res = handle_pre_tool_use(
                    {
                        "conversationId": "c2",
                        "cwd": str(repo),
                        "lastUserInput": "Use SQLite WAL on NVMe and push only feature branches",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "a.py")}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(write_res, {"decision": "allow"})

    def test_short_continuation_and_subagent_bypass_question_gate(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            for msg in ("nastavi", "da", "/compact"):
                self.assertEqual(
                    handle_pre_invocation({"conversationId": "c3", "cwd": str(repo), "lastUserInput": msg, "invocationNum": 1}, cfg, store),
                    {},
                )
            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}) as ev:
                res = handle_pre_tool_use(
                    {
                        "conversationId": "sub-1",
                        "parentConversationId": "parent-123",
                        "cwd": str(repo),
                        "lastUserInput": "Implement module x",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "x.py")}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "allow"})
            ev.assert_called_once()

    def test_ui_meta_fast_allow_and_sudo_allowed_after_clarification(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            st = store.load_session("c4")
            st["clarified"] = True
            store.save_session("c4", st)

            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}) as ev:
                for tool in ("update_focus", "update_steps"):
                    r = handle_pre_tool_use(
                        {"conversationId": "c4", "cwd": str(repo), "lastUserInput": "Restart ollama daemon", "toolCall": {"name": tool, "args": {}}},
                        cfg,
                        store,
                        judge,
                    )
                    self.assertEqual(r, {"decision": "allow"})
                ev.assert_not_called()

                sudo_res = handle_pre_tool_use(
                    {
                        "conversationId": "c4",
                        "cwd": str(repo),
                        "lastUserInput": "Restart ollama daemon",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl restart ollama"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(sudo_res, {"decision": "allow"})
                ev.assert_called_once()

    def test_shell_redirection_requires_clarification_while_read_probe_allowed(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}) as ev:
                deny_res = handle_pre_tool_use(
                    {
                        "conversationId": "c5",
                        "cwd": str(repo),
                        "lastUserInput": "Create a new config system in this repository",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "cat <<'EOF' > x.py\nprint(1)\nEOF"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(deny_res["decision"], "deny")
                ev.assert_not_called()

                read_res = handle_pre_tool_use(
                    {
                        "conversationId": "c5",
                        "cwd": str(repo),
                        "lastUserInput": "Create a new config system in this repository",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status --short"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(read_res, {"decision": "allow"})
                ev.assert_called_once()

    def test_reality_drift_returns_deny_not_ask(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use, handle_session_start, tail_transcript

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            with patch.object(judge, "warm_ollama", return_value=True):
                start_res = handle_session_start({"conversationId": "c6", "cwd": str(repo)}, cfg, store, judge)
            self.assertIn("<JUDGEGUARD_NVME>", start_res["injectSteps"][0]["systemMessage"]["systemMessage"])

            tx = repo / "transcript.jsonl"
            tx.write_text('{"content":"line1"}\n{"content":"final summary"}\n', encoding="utf-8")
            self.assertIn("final summary", tail_transcript(str(tx)))

            st = store.load_session("c6")
            st["clarified"] = True
            store.save_session("c6", st)
            with patch.object(judge, "evaluate_step", return_value={"ok": False, "why": "Unrelated target foo.py", "backend": "cloud", "authoritative": True}):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "c6",
                        "cwd": str(repo),
                        "lastUserInput": "Fix auth",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "foo.py")}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "deny", "reason": "[JudgeGuard] Unrelated target foo.py"})

    def test_subagent_empty_last_user_input_reads_transcript_prompt(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            tx = repo / "sub_tx.jsonl"
            tx.write_text(
                json.dumps({"step_index": 1, "source": "SYSTEM", "content": "Perform a read-only Senior Code Review of hooks"}) + "\n",
                encoding="utf-8",
            )
            seen = {}

            def fake_eval(payload):
                seen.update(payload)
                return {"ok": True, "why": "", "backend": "ollama", "authoritative": True}

            with patch.object(judge, "evaluate_step", side_effect=fake_eval):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "sub-empty-prompt",
                        "parentConversationId": "parent-0",
                        "cwd": str(repo),
                        "lastUserInput": "",
                        "transcriptPath": str(tx),
                        "toolCall": {"name": "read_file", "args": {"Path": str(tx)}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "allow"})
            self.assertIn("Senior Code Review", seen.get("user_prompt", ""))

    def test_serbian_continuation_directives_preserve_clarified_state(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            handle_pre_invocation(
                {"conversationId": "c-cont", "cwd": str(repo), "lastUserInput": "Implement feature X", "invocationNum": 1},
                cfg,
                store,
            )
            handle_pre_tool_use(
                {
                    "conversationId": "c-cont",
                    "cwd": str(repo),
                    "lastUserInput": "Implement feature X",
                    "toolCall": {"name": "ask_question", "args": {}},
                },
                cfg,
                store,
                judge,
            )
            for phrase in ("nemoj da zaustavljas zadakat???! zavrsi ga", "zavrsi sve end to end"):
                inv = handle_pre_invocation(
                    {"conversationId": "c-cont", "cwd": str(repo), "lastUserInput": phrase, "invocationNum": 6},
                    cfg,
                    store,
                )
                self.assertEqual(inv, {})
                self.assertTrue(store.load_session("c-cont")["clarified"])
                with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}):
                    w = handle_pre_tool_use(
                        {
                            "conversationId": "c-cont",
                            "cwd": str(repo),
                            "lastUserInput": phrase,
                            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "a.py"), "Target": "x"}},
                        },
                        cfg,
                        store,
                        judge,
                    )
                    self.assertEqual(w, {"decision": "allow"})

    def test_summarize_action_distinguishes_distinct_edit_hunks(self):
        from lib.gate import _summarize_action

        s1 = _summarize_action("edit_file", {"Path": "judge_guard.py", "Target": "PROJECT_ESSENCE = 'old'"})
        s2 = _summarize_action("edit_file", {"Path": "judge_guard.py", "Target": "def _is_dangerous_command(self):"})
        self.assertIn("judge_guard.py", s1)
        self.assertNotEqual(s1, s2)

    def test_summarize_action_distinguishes_read_file_line_ranges(self):
        from lib.gate import _summarize_action

        s1 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 1, "EndLine": 95})
        s2 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 210, "EndLine": 305})
        self.assertIn("[L1-95]", s1)
        self.assertIn("[L210-305]", s2)
        self.assertNotEqual(s1, s2)

    def test_pretool_filters_unrelated_prior_err_and_flags_exact_retry(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use
        from lib.logger import handle_post_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            real_file = repo / "docker-compose.yml"
            real_file.write_text("services: {}\n", encoding="utf-8")
            handle_post_tool_use(
                {
                    "conversationId": "c-err-filter",
                    "cwd": str(repo),
                    "stepIdx": 14,
                    "lastUserInput": "Inspect compose config",
                    "error": "file does not exist",
                    "toolCall": {"name": "read_file", "args": {"Path": str(repo / "missing.json")}},
                },
                cfg,
                store,
            )
            handle_post_tool_use(
                {
                    "conversationId": "c-err-filter",
                    "cwd": str(repo),
                    "stepIdx": 15,
                    "lastUserInput": "Inspect compose config",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                    "error": "exit status 1",
                },
                cfg,
                store,
            )

            captured_payloads = []

            def fake_eval(payload):
                captured_payloads.append(payload)
                return {"ok": True, "why": "", "backend": "ollama", "authoritative": True}

            with patch.object(judge, "evaluate_step", side_effect=fake_eval):
                handle_pre_tool_use(
                    {
                        "conversationId": "c-err-filter",
                        "cwd": str(repo),
                        "lastUserInput": "Inspect compose config",
                        "toolCall": {"name": "read_file", "args": {"Path": str(real_file), "StartLine": 1, "EndLine": 50}},
                    },
                    cfg,
                    store,
                    judge,
                )
                handle_pre_tool_use(
                    {
                        "conversationId": "c-err-filter",
                        "cwd": str(repo),
                        "lastUserInput": "Inspect compose config",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            first = captured_payloads[0]
            self.assertEqual(first["workflow_trace"], [])
            self.assertNotIn("git_branch", first["grounding"])
            self.assertNotIn("repeats_failed_step", first["grounding"])
            self.assertTrue(first["grounding"]["target_exists"])

            second = captured_payloads[1]
            self.assertEqual(len(second["workflow_trace"]), 1)
            self.assertIn("-> err", second["workflow_trace"][0])
            self.assertTrue(second["grounding"].get("repeats_failed_step"))

    def test_pretool_allows_systemctl_user_and_ollama_read_probes(self):
        from lib.gate import classify_tool

        self.assertEqual(
            classify_tool("run_command", {"CommandLine": "systemctl --user status ollama-local --no-pager"}),
            "read_only",
        )
        self.assertEqual(classify_tool("run_command", {"CommandLine": "ollama ps"}), "read_only")
        self.assertEqual(
            classify_tool("run_command", {"CommandLine": "systemctl --user restart ollama-local"}),
            "mutating",
        )


class TestLogger(unittest.TestCase):
    def test_post_tool_use_tracks_touched_files_and_logs_zero_network(self):
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# WORK_LOG\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme")})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()

            p1 = {
                "conversationId": "c-log-1",
                "cwd": str(repo),
                "stepIdx": 3,
                "lastUserInput": "Implement authentication middleware cleanly",
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "auth.py")}},
            }
            p2 = {
                "conversationId": "c-log-1",
                "cwd": str(repo),
                "stepIdx": 4,
                "lastUserInput": "Implement authentication middleware cleanly",
                "toolCall": {"name": "write_file", "args": {"TargetFile": "src/token.py"}},
            }
            self.assertEqual(handle_post_tool_use(p1, cfg, store), {})
            self.assertEqual(handle_post_tool_use(p2, cfg, store), {})

            st = store.load_session("c-log-1")
            self.assertEqual(st["touched_files"], ["src/auth.py", "src/token.py"])
            self.assertEqual(st["turn_tool_calls"], 2)
            trace = store.recent_workflow_trace("c-log-1", limit=5)
            self.assertEqual(len(trace), 2)
            wl_lines = [ln for ln in (repo / "WORK_LOG.md").read_text(encoding="utf-8").splitlines() if "🟡 Starting" in ln]
            self.assertEqual(len(wl_lines), 1)

    def test_worklog_missing_trailing_newline(self):
        from lib.logger import append_worklog_entry

        with tempfile.TemporaryDirectory() as tmp:
            wl = Path(tmp) / "WORK_LOG.md"
            wl.write_text("# Log", encoding="utf-8")
            append_worklog_entry(wl, "🟡 Starting Update hooks")
            append_worklog_entry(wl, "✅ Completed Update hooks")
            self.assertEqual(
                wl.read_text(encoding="utf-8"),
                "# Log\n🟡 Starting Update hooks\n✅ Completed Update hooks\n",
            )

    def test_post_tool_use_logs_error_status(self):
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme")})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()

            res = handle_post_tool_use(
                {
                    "conversationId": "c-log-err",
                    "cwd": str(repo),
                    "stepIdx": 7,
                    "lastUserInput": "Run unit tests",
                    "error": "exit status 1",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                },
                cfg,
                store,
            )
            self.assertEqual(res, {})
            trace = store.recent_workflow_trace("c-log-err", limit=5)
            self.assertTrue(trace and "-> err" in trace[-1])
            self.assertIn("🛑", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))


class TestGitHubSync(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> str:
        import subprocess

        res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
        return res.stdout.strip()

    def _init_repo_with_remote(self, root: Path, branch: str = "feat/hooks") -> tuple[Path, Path]:
        import subprocess

        bare = root / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        repo = root / "repo"
        repo.mkdir()
        self._git(repo, "init", "-b", branch)
        self._git(repo, "config", "user.name", "JudgeGuard Test")
        self._git(repo, "config", "user.email", "jg@example.com")
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "dirty_preexisting.txt").write_text("v1\n", encoding="utf-8")
        (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
        self._git(repo, "add", "README.md", "dirty_preexisting.txt", "WORK_LOG.md")
        self._git(repo, "commit", "-m", "init")
        self._git(repo, "remote", "add", "origin", str(bare))
        self._git(repo, "push", "-u", "origin", branch)
        return repo, bare

    def test_stop_short_circuits_non_normal_and_continuation(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self._init_repo_with_remote(root)
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            before_sha = self._git(repo, "rev-parse", "HEAD")

            with patch.object(judge, "evaluate_stop") as ev:
                r_cancel = handle_stop(
                    {"conversationId": "s1", "cwd": str(repo), "terminationReason": "USER_CANCELED", "continuationActive": False, "lastUserInput": "Do work"},
                    cfg,
                    store,
                    judge,
                )
                r_cont = handle_stop(
                    {"conversationId": "s1", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Do work"},
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(r_cancel, {})
                self.assertEqual(r_cont, {})
                ev.assert_not_called()
            self.assertEqual(self._git(repo, "rev-parse", "HEAD"), before_sha)

    def test_stop_coherence_failure_blocks_commit_and_continues(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self._init_repo_with_remote(root)
            (repo / "feature.py").write_text("print(1)\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s2")
            st["touched_files"] = ["feature.py"]
            store.save_session("s2", st)
            judge = HybridLLMJudge(cfg)
            before_sha = self._git(repo, "rev-parse", "HEAD")

            with patch.object(judge, "evaluate_stop", return_value={"ok": False, "why": "Tests were not executed", "backend": "cloud", "authoritative": True}):
                res = handle_stop(
                    {"conversationId": "s2", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Add feature.py and run tests"},
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "continue", "reason": "[JudgeGuard Stop] Tests were not executed"})
            self.assertEqual(self._git(repo, "rev-parse", "HEAD"), before_sha)

    def test_stop_clean_diff_and_preexisting_dirty_ignored(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self._init_repo_with_remote(root, branch="feat/hooks")
            (repo / "dirty_preexisting.txt").write_text("v2 dirty wip\n", encoding="utf-8")
            (repo / "wip_untracked.txt").write_text("keep untracked\n", encoding="utf-8")
            (repo / "feature.py").write_text("def ok(): return True\n", encoding="utf-8")

            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s3")
            st["touched_files"] = ["feature.py"]
            store.save_session("s3", st)
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                res = handle_stop(
                    {"conversationId": "s3", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Implement feature.py cleanly"},
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {})
            committed_files = self._git(repo, "show", "--name-only", "--pretty=format:", "HEAD").splitlines()
            self.assertIn("feature.py", committed_files)
            self.assertNotIn("dirty_preexisting.txt", committed_files)
            self.assertNotIn("wip_untracked.txt", committed_files)
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/feat/hooks"), self._git(repo, "rev-parse", "HEAD"))
            self.assertIn("✅ Completed", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))

            st2 = store.load_session("s3-clean")
            st2["touched_files"] = ["README.md"]
            store.save_session("s3-clean", st2)
            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                res_clean = handle_stop(
                    {"conversationId": "s3-clean", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Inspect README"},
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res_clean, {})

    def test_stop_default_branch_queues_sync_and_replays_on_session_start(self):
        from unittest.mock import patch
        from lib.gate import handle_session_start
        from lib.github_sync import handle_stop, replay_pending_sync
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self._init_repo_with_remote(root, branch="master")
            remote_before = self._git(bare, "rev-parse", "refs/heads/master")
            (repo / "m_change.py").write_text("x = 1\n", encoding="utf-8")

            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s4")
            st["touched_files"] = ["m_change.py"]
            store.save_session("s4", st)
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                handle_stop(
                    {"conversationId": "s4", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Update module"},
                    cfg,
                    store,
                    judge,
                )

            local_sha = self._git(repo, "rev-parse", "HEAD")
            self.assertIn("m_change.py", self._git(repo, "show", "--name-only", "--pretty=format:", "HEAD").splitlines())
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/master"), remote_before)
            self.assertTrue(store.sync_queue_path.is_file() and local_sha in store.sync_queue_path.read_text(encoding="utf-8"))
            self.assertEqual(replay_pending_sync(cfg, store), 0)

            (repo / ".judgeguard.json").write_text(json.dumps({"allow_push_default_branch": True}), encoding="utf-8")
            cfg_allow = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            with patch.object(judge, "warm_ollama", return_value=True):
                handle_session_start({"conversationId": "s4-next", "cwd": str(repo)}, cfg_allow, store, judge)
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/master"), local_sha)

    def test_stop_non_git_workspace_graceful(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nongit = root / "plain_dir"
            nongit.mkdir()
            (nongit / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(cwd=nongit, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}):
                res = handle_stop(
                    {"conversationId": "s5", "cwd": str(nongit), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Write notes"},
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {})
            self.assertIn("✅ Completed", (nongit / "WORK_LOG.md").read_text(encoding="utf-8"))

    def test_per_tool_commit_mode_opt_in(self):
        from lib.github_sync import maybe_commit_per_tool
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self._init_repo_with_remote(root, branch="feat/pertool")
            (repo / "step1.py").write_text("a = 1\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_COMMIT_MODE": "per_tool"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s6")
            st["touched_files"] = ["step1.py"]
            st["active_topic_prompt"] = "Add step1.py"
            result = maybe_commit_per_tool(repo, st, cfg, store)
            self.assertIsNotNone(result)
            self.assertIn(result["status"], {"committed_pushed", "committed_queued"})

    def test_stop_skips_audit_and_commit_when_not_fully_idle(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self._init_repo_with_remote(root)
            (repo / "wip.py").write_text("x = 1\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s-idle")
            st["touched_files"] = ["wip.py"]
            store.save_session("s-idle", st)
            judge = HybridLLMJudge(cfg)
            before_sha = self._git(repo, "rev-parse", "HEAD")

            with patch.object(judge, "evaluate_stop") as ev:
                res = handle_stop(
                    {
                        "conversationId": "s-idle",
                        "cwd": str(repo),
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "fullyIdle": False,
                        "lastUserInput": "Run subagent review",
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {})
            ev.assert_not_called()
            self.assertEqual(self._git(repo, "rev-parse", "HEAD"), before_sha)


if __name__ == "__main__":
    unittest.main()
