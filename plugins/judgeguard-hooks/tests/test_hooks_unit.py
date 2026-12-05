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


if __name__ == "__main__":
    unittest.main()
