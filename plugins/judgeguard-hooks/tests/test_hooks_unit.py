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


if __name__ == "__main__":
    unittest.main()
