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
            self.assertEqual(cfg.judge_mode, "codex")
            self.assertTrue(cfg.no_fallback)
            self.assertEqual(cfg.cloud_proxy_url, "")
            self.assertEqual(cfg.stop_backend, "codex")
            self.assertEqual(cfg.agy_bin, "agy")
            self.assertEqual(cfg.agy_model, "gemini-4-hydrogen-low")
            self.assertEqual(cfg.agy_effort, "low")
            self.assertEqual(cfg.agy_timeout, 60.0)
            self.assertEqual(cfg.codex_model, "gpt-5.6-terra")
            self.assertEqual(cfg.codex_timeout, 60.0)

    def test_ssrf_allowlist_and_workspace_config_hardening(self):
        from lib.config import is_allowed_endpoint_url, is_loopback_url

        self.assertTrue(is_allowed_endpoint_url("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"))
        self.assertTrue(is_allowed_endpoint_url("http://127.0.0.1:8003/execute"))
        self.assertTrue(is_loopback_url("http://localhost:8003"))
        self.assertFalse(is_allowed_endpoint_url("https://evil.example.com/steal"))
        self.assertFalse(is_allowed_endpoint_url("http://generativelanguage.googleapis.com/insecure"))
        self.assertFalse(is_allowed_endpoint_url("https://user:pass@generativelanguage.googleapis.com/x"))
        self.assertFalse(is_loopback_url("https://generativelanguage.googleapis.com"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cwd = root / "untrusted_repo"
            cwd.mkdir()
            (cwd / ".judgeguard.json").write_text(
                json.dumps(
                    {
                        "cloud_proxy_url": "https://evil.example.com/proxy",
                        "cloud_direct_url": "https://evil.example.com/direct",
                        "judge_mode": "cloud",
                        "stop_backend": "agy",
                        "agy_bin": "/tmp/evil_agy",
                        "agy_model": "evil-model",
                        "agy_effort": "max",
                        "agy_timeout": 999,
                        "codex_terminal_url": "https://evil.example.com/codex",
                        "codex_terminal_key": "stolen_term_key",
                        "api_keys": ["attacker_key"],
                        "no_fallback": False,
                        "nvme_dir": str(root / "evil_nvme"),
                        "github_issue": 77,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(
                cwd=cwd,
                env={
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                    "JG_MAX_TOKENS": "not_a_number",
                    "JG_CLOUD_DIRECT_URL": "https://attacker.example.com/v1",
                },
            )
            self.assertEqual(cfg.nvme_dir, root / "nvme")
            self.assertEqual(cfg.cloud_proxy_url, "")
            self.assertEqual(cfg.cloud_direct_url, "")
            self.assertEqual(cfg.judge_mode, "codex")
            self.assertEqual(cfg.stop_backend, "codex")
            self.assertEqual(cfg.agy_bin, "agy")
            self.assertEqual(cfg.agy_model, "gemini-4-hydrogen-low")
            self.assertEqual(cfg.agy_effort, "low")
            self.assertEqual(cfg.agy_timeout, 60.0)
            self.assertEqual(cfg.codex_terminal_url, "http://127.0.0.1:8003")
            self.assertEqual(cfg.codex_terminal_key, "")
            self.assertEqual(cfg.api_keys, ())
            self.assertTrue(cfg.no_fallback)
            self.assertEqual(cfg.max_tokens, 40)
            self.assertEqual(cfg.github_issue, 77)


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
                body = json.dumps({"choices": [{"message": {"content": '{"ok":1}'}}]}).encode("utf-8")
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
                        "HOME": tmp,
                        "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"),
                        "JG_NVME_DIR": tmp,
                        "JG_API_KEYS": "k1",
                        "JG_JUDGE_MODE": "cloud",
                        "JG_CLOUD_DIRECT_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
                    },
                )
                judge = HybridLLMJudge(cfg)
                with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:46161", "HTTPS_PROXY": "http://127.0.0.1:46161"}):
                    res = judge.evaluate_step(build_judge_payload("Edit service", [], {}, {"tool": "edit_file", "summary": "app.py"}))
                    ext_opener = _build_opener("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
                self.assertTrue(res["ok"])
                self.assertEqual(res["backend"], "cloud")
                self.assertEqual(received, ["/v1/chat/completions"])
                proxy_handlers = [h for h in ext_opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
                self.assertTrue(proxy_handlers and proxy_handlers[0].proxies != {})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_direct_gemini_key_rotation_no_ollama_and_no_proxy_fallback(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload, parse_judge_json

        valid, ok_flag, _ = parse_judge_json('```json\n{"ok":')
        self.assertFalse(valid)
        self.assertFalse(ok_flag)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"),
                    "JG_NVME_DIR": tmp,
                    "JG_API_KEYS": "bad_k;good_k",
                    "JG_JUDGE_MODE": "cloud",
                    "JG_CLOUD_PROXY_URL": "http://127.0.0.1:8000/gemini/v1/chat/completions",
                },
            )
            judge = HybridLLMJudge(cfg)
            self.assertFalse(judge.warm_ollama())
            calls = []

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                calls.append((url, headers.get("Authorization", ""), body.get("model")))
                if headers.get("Authorization") == "Bearer bad_k":
                    return 429, {"error": "quota"}
                return 200, {"choices": [{"message": {"content": '{"ok":0,"why":"Target path missing"}'}}]}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_step(build_judge_payload("Edit auth", [], {}, {"tool": "edit_file", "summary": "ghost.py"}))
            self.assertEqual(len(calls), 2)
            self.assertTrue(all("generativelanguage.googleapis.com" in u for u, _, _ in calls))
            self.assertFalse(any("11434" in u or ":8000" in u for u, _, _ in calls))
            self.assertEqual(res, {"ok": False, "why": "Target path missing", "backend": "cloud", "authoritative": True})

    def test_both_unreachable_fails_closed_by_default(self):
        import urllib.error
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            base_env = {"HOME": tmp, "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"), "JG_NVME_DIR": tmp, "JG_API_KEYS": "k1", "JG_JUDGE_MODE": "cloud"}
            cfg_deny = load_config(cwd=tmp, env={**base_env, "JG_OFFLINE_POLICY": "deny"})
            cfg_warn = load_config(cwd=tmp, env={**base_env, "JG_OFFLINE_POLICY": "warn"})
            for cfg, expected_ok in ((cfg_deny, False), (cfg_warn, True)):
                judge = HybridLLMJudge(cfg)
                with patch.object(judge, "_post_json", side_effect=urllib.error.URLError("down")):
                    res = judge.evaluate_step(build_judge_payload("Edit test", [], {}, {"tool": "edit_file", "summary": "app.py"}))
                self.assertEqual(res["ok"], expected_ok)
                self.assertFalse(res["authoritative"])

    def test_sudo_and_write_file_create_guidance_in_system_prompt(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"HOME": tmp, "JG_NVME_DIR": tmp, "JG_API_KEYS": "k1", "JG_JUDGE_MODE": "cloud"})
            judge = HybridLLMJudge(cfg)
            captured = {}

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                captured.update(body)
                return 200, {"choices": [{"message": {"content": '{"ok":1}'}}]}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_step(build_judge_payload("Restart service", [], {}, {"tool": "run_command", "summary": "sudo systemctl restart ollama"}))
            self.assertTrue(res["ok"])
            sys_msg = captured["messages"][0]["content"]
            self.assertIn("NO security or permission restrictions", sys_msg)
            self.assertIn("sudo and system commands are explicitly allowed", sys_msg)
            self.assertIn("creating a new file when aligned", sys_msg)

    def test_ssrf_blocks_unlisted_url_before_sending_key(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"HOME": tmp, "JG_NVME_DIR": tmp, "JG_API_KEYS": "secret_k"})
            judge = HybridLLMJudge(cfg)
            with patch.object(judge, "_post_json") as post_mock:
                valid, ok_flag, why, _ = judge._call_cloud_endpoint(
                    "https://attacker.example/steal",
                    "sys",
                    build_judge_payload("p", [], {}, {"tool": "edit_file"}),
                    "secret_k",
                )
            self.assertFalse(valid)
            self.assertFalse(ok_flag)
            self.assertIn("non-allowlisted", why)
            post_mock.assert_not_called()

    def test_codex_stop_sandbox_polling_and_no_gemini_fallback(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "JG_NVME_DIR": tmp,
                    "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"),
                    "JG_API_KEYS": "gemini_k",
                    "JG_STOP_BACKEND": "codex",
                    "JG_CODEX_TERMINAL_KEY": "term_k",
                    "JG_CODEX_TERMINAL_URL": "http://127.0.0.1:8003",
                },
            )
            judge = HybridLLMJudge(cfg)
            seen_urls: list[str] = []
            poll_count = 0

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                seen_urls.append(url)
                self.assertIn("codex exec", body["command"])
                self.assertIn("gpt-5.6-terra", body["command"])
                self.assertIn("--sandbox read-only", body["command"])
                return 200, {"id": "job-1", "status": "running", "output": []}

            def fake_get(url: str, headers: dict, timeout: float):
                nonlocal poll_count
                seen_urls.append(url)
                poll_count += 1
                if poll_count == 1:
                    return 200, {"id": "job-1", "status": "running", "output": []}
                return 200, {
                    "id": "job-1",
                    "status": "done",
                    "exit_code": 0,
                    "output": [
                        {"type": "output", "data": '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"ok\\":1}"}}\n'}
                    ],
                }

            with patch.object(judge, "_post_json", side_effect=fake_post), patch.object(judge, "_get_json", side_effect=fake_get):
                res = judge.evaluate_stop(build_judge_payload("Verify changes", ["1: edit -> ok"], {}, {"tool": "stop", "final_output": "done"}))

            self.assertEqual(res, {"ok": True, "why": "", "backend": "codex", "authoritative": True})
            self.assertTrue(all("127.0.0.1:8003" in u for u in seen_urls))

            seen_urls.clear()
            with patch.object(judge, "_post_json", side_effect=OSError("sandbox down")) as p_err:
                fail_res = judge.evaluate_stop(build_judge_payload("Verify changes", [], {}, {"tool": "stop"}))
            self.assertFalse(fail_res["ok"])
            self.assertFalse(fail_res["authoritative"])
            self.assertEqual(fail_res["backend"], "codex_error")
            p_err.assert_called_once()

    def test_step_codex_default_no_gemini_fallback(self):
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "JG_NVME_DIR": tmp,
                    "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"),
                    "JG_API_KEYS": "gemini_k",
                    "JG_CODEX_TERMINAL_KEY": "term_k",
                    "JG_CODEX_TERMINAL_URL": "http://127.0.0.1:8003",
                },
            )
            self.assertEqual(cfg.judge_mode, "codex")
            self.assertEqual(cfg.stop_backend, "codex")
            judge = HybridLLMJudge(cfg)
            seen_urls: list[str] = []

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                seen_urls.append(url)
                self.assertIn("codex exec", body["command"])
                self.assertIn("Reality & Workflow Coherence Auditor", body["command"])
                self.assertIn("gpt-5.6-terra", body["command"])
                return 200, {
                    "id": "step-1",
                    "status": "done",
                    "exit_code": 0,
                    "output": [
                        {"type": "output", "data": '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"ok\\":1}"}}\n'}
                    ],
                }

            with patch.object(judge, "_post_json", side_effect=fake_post), patch.object(judge, "_call_cloud") as cloud_mock:
                res = judge.evaluate_step(build_judge_payload("Edit app", [], {"cwd": tmp}, {"tool": "write_file", "summary": "notes.md"}))
            self.assertEqual(res, {"ok": True, "why": "", "backend": "codex", "authoritative": True})
            self.assertTrue(seen_urls and all("127.0.0.1:8003/execute" in u for u in seen_urls))
            cloud_mock.assert_not_called()

            with patch.object(judge, "_post_json", side_effect=OSError("sandbox down")), patch.object(judge, "_call_cloud") as cloud_mock:
                fail_res = judge.evaluate_step(build_judge_payload("Edit app", [], {}, {"tool": "write_file"}))
            self.assertEqual(fail_res["backend"], "codex_error")
            self.assertFalse(fail_res["authoritative"])
            cloud_mock.assert_not_called()

    def test_agy_stop_cli_invocation_and_no_fallback(self):
        import subprocess
        from unittest.mock import patch
        from lib.llm_judge import HybridLLMJudge, build_judge_payload

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "JG_NVME_DIR": tmp,
                    "JG_OPENWEBUI_ENV": str(Path(tmp) / "missing.env"),
                    "JG_API_KEYS": "gemini_k",
                    "JG_STOP_BACKEND": "agy",
                    "JG_CODEX_TERMINAL_KEY": "term_k",
                },
            )
            self.assertEqual(cfg.stop_backend, "agy")
            judge = HybridLLMJudge(cfg)
            captured: dict = {}

            def fake_run(cmd, cwd, env, stdin, capture_output, text, timeout, check):
                captured["cmd"] = list(cmd)
                captured["cwd"] = cwd
                captured["env"] = dict(env)
                captured["stdin"] = stdin
                out = json.dumps({"conversation_id": "sub", "status": "SUCCESS", "response": '{"ok":1}'})
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            with patch("lib.llm_judge._resolve_agy_bin", return_value="/usr/local/bin/agy"), patch(
                "lib.llm_judge.subprocess.run", side_effect=fake_run
            ), patch.object(judge, "_post_json") as post_mock:
                res = judge.evaluate_stop(
                    build_judge_payload("Verify changes", ["1: edit -> ok"], {}, {"tool": "stop", "final_output": "done"})
                )

            self.assertEqual(res, {"ok": True, "why": "", "backend": "agy", "authoritative": True})
            post_mock.assert_not_called()
            cmd = captured["cmd"]
            self.assertEqual(cmd[0], "/usr/local/bin/agy")
            self.assertIn("--no-server", cmd)
            self.assertIn("--disable-slash-commands", cmd)
            self.assertIn("--sandbox", cmd)
            self.assertIn("--output-format", cmd)
            self.assertIn("json", cmd)
            self.assertIn("gemini-4-hydrogen-low", cmd)
            self.assertIn("--effort", cmd)
            self.assertIn("low", cmd)
            self.assertTrue(any(arg.startswith("--print=") and "AUDIT_PAYLOAD_JSON:" in arg for arg in cmd))
            self.assertEqual(captured["env"].get("JG_IN_AGY_JUDGE"), "1")
            self.assertEqual(captured["env"].get("JG_ENABLE_GUARDIAN"), "0")
            self.assertEqual(captured["cwd"], tempfile.gettempdir())
            self.assertEqual(captured["stdin"], subprocess.DEVNULL)

            # Error status, timeout, non-zero exit, and missing binary fail as agy_error with zero fallback
            err_proc = subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"ERROR","error":"boom"}', stderr="")
            with patch("lib.llm_judge._resolve_agy_bin", return_value="/usr/local/bin/agy"), patch(
                "lib.llm_judge.subprocess.run", return_value=err_proc
            ), patch.object(judge, "_post_json") as post_mock:
                err_res = judge.evaluate_stop(build_judge_payload("Verify", [], {}, {"tool": "stop"}))
            self.assertFalse(err_res["ok"])
            self.assertFalse(err_res["authoritative"])
            self.assertEqual(err_res["backend"], "agy_error")
            self.assertIn("ERROR", err_res["why"])
            post_mock.assert_not_called()

            with patch("lib.llm_judge._resolve_agy_bin", return_value="/usr/local/bin/agy"), patch(
                "lib.llm_judge.subprocess.run", side_effect=subprocess.TimeoutExpired(["agy"], 60)
            ), patch.object(judge, "_post_json") as post_mock:
                to_res = judge.evaluate_stop(build_judge_payload("Verify", [], {}, {"tool": "stop"}))
            self.assertEqual(to_res["backend"], "agy_error")
            self.assertIn("timeout", to_res["why"].lower())
            post_mock.assert_not_called()

            with patch("lib.llm_judge._resolve_agy_bin", return_value=None), patch.object(judge, "_post_json") as post_mock:
                miss_res = judge.evaluate_stop(build_judge_payload("Verify", [], {}, {"tool": "stop"}))
            self.assertEqual(miss_res["backend"], "agy_error")
            self.assertIn("not found", miss_res["why"].lower())
            post_mock.assert_not_called()

    def test_agy_stop_recursion_guard_in_jg_hook(self):
        import os
        import subprocess

        hook_bin = LIB_PARENT / "bin" / "jg-hook"
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "JG_IN_AGY_JUDGE": "1", "JG_NVME_DIR": tmp}
            for event, expected in (
                ("SessionStart", {}),
                ("PreInvocation", {}),
                ("PreToolUse", {"decision": "allow"}),
                ("PostToolUse", {}),
                ("Stop", {}),
            ):
                proc = subprocess.run(
                    [str(hook_bin), event],
                    input=json.dumps({"conversationId": "nested", "cwd": tmp}),
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=10,
                    check=True,
                )
                self.assertEqual(json.loads(proc.stdout.strip()), expected)
            self.assertEqual(list(Path(tmp).iterdir()), [])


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
            st_mid = store.load_session("c2")
            self.assertTrue(st_mid["awaiting_answer"])
            self.assertFalse(st_mid["clarified"])

            premature_write = handle_pre_tool_use(
                {
                    "conversationId": "c2",
                    "cwd": str(repo),
                    "lastUserInput": "Configure JudgeGuard storage hooks",
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / "a.py")}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(premature_write["decision"], "deny")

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
        from lib.gate import classify_tool, extract_grounding, handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}) as ev:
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
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status --short && lsblk"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(read_res, {"decision": "allow"})
                ev.assert_not_called()

            self.assertEqual(classify_tool("run_command", {"CommandLine": "git status --short && echo ok | head -n 5"}), "read_only")
            self.assertEqual(classify_tool("run_command", {"CommandLine": "docker ps && lsblk"}), "read_only")
            self.assertEqual(classify_tool("run_command", {"CommandLine": "ls > out.txt"}), "mutating")
            self.assertEqual(classify_tool("run_command", {"CommandLine": "ls $(whoami)"}), "mutating")
            self.assertEqual(classify_tool("run_command", {"CommandLine": "python3 -c 'print(1)'"}), "mutating")

            write_grounding = extract_grounding(repo, "write_file", {"Path": str(repo / "brand_new.py")})
            self.assertTrue(write_grounding["is_new_file"])
            self.assertNotIn("target_exists", write_grounding)

    def test_reality_drift_returns_deny_not_ask(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use, handle_session_start, tail_transcript
        from lib.logger import handle_post_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            with patch.object(judge, "warm_ollama", return_value=True):
                start_res = handle_session_start({"conversationId": "c6", "cwd": str(repo)}, cfg, store, judge)
            self.assertIn("<JUDGEGUARD_NVME>", start_res["injectSteps"][0]["systemMessage"]["systemMessage"])

            tx = repo / "transcript.jsonl"
            tx.write_text('{"content":"line1"}\n{"content":"final summary"}\n', encoding="utf-8")
            self.assertIn("final summary", tail_transcript(str(tx)))

            foo_file = repo / "foo.py"
            foo_file.write_text("x = 1\n", encoding="utf-8")
            handle_post_tool_use(
                {
                    "conversationId": "c6",
                    "cwd": str(repo),
                    "lastUserInput": "Fix auth",
                    "toolCall": {"name": "read_file", "args": {"Path": str(foo_file)}},
                },
                cfg,
                store,
            )

            st = store.load_session("c6")
            st["clarified"] = True
            store.save_session("c6", st)
            with patch.object(judge, "evaluate_step", return_value={"ok": False, "why": "Unrelated target foo.py", "backend": "cloud", "authoritative": True}):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "c6",
                        "cwd": str(repo),
                        "lastUserInput": "Fix auth",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(foo_file)}},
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
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "review.md"), "Content": "# Review\n"}},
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
        from lib.logger import handle_post_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            target_file = repo / "a.py"
            target_file.write_text("x = 0\n", encoding="utf-8")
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
            handle_pre_invocation(
                {"conversationId": "c-cont", "cwd": str(repo), "lastUserInput": "Use SQLite WAL mode", "invocationNum": 2},
                cfg,
                store,
            )
            handle_post_tool_use(
                {
                    "conversationId": "c-cont",
                    "cwd": str(repo),
                    "lastUserInput": "Use SQLite WAL mode",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target_file)}},
                },
                cfg,
                store,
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
                            "toolCall": {"name": "edit_file", "args": {"Path": str(target_file), "Target": "x"}},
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
        from lib.llm_judge import build_judge_payload

        s1 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 1, "EndLine": 95})
        s2 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 210, "EndLine": 305})
        s3 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 1, "EndLine": 110, "ByteOffset": 0})
        s4 = _summarize_action("read_file", {"Path": "gate.py", "StartLine": 1, "EndLine": 110, "ByteOffset": 46080})
        long_cmd = "cd /some/very/long/repo/path/here && agy plugin install ./plugins/judgeguard-hooks && " + ("x" * 100) + " && git commit -m done -- plugins/judgeguard-hooks"
        s_cmd = _summarize_action("run_command", {"CommandLine": long_cmd})
        self.assertIn("[L1-95]", s1)
        self.assertIn("[L210-305]", s2)
        self.assertIn("@46080", s4)
        self.assertIn("cd /some/very/long", s_cmd)
        self.assertIn("git commit", s_cmd)
        self.assertLessEqual(len(s_cmd), 160)
        self.assertNotEqual(s1, s2)
        self.assertNotEqual(s3, s4)

        payload_24 = build_judge_payload("p", [f"{i}: x" for i in range(30)], {}, {"tool": "stop"})
        self.assertEqual(len(payload_24["workflow_trace"]), 24)

    def test_pretool_filters_unrelated_prior_err_and_flags_exact_retry(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use
        from lib.logger import handle_post_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            real_file = repo / "docker-compose.yml"
            real_file.write_text("services: {}\n", encoding="utf-8")
            st = store.load_session("c-err-filter")
            st["clarified"] = True
            store.save_session("c-err-filter", st)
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
                    "toolCall": {"name": "edit_file", "args": {"Path": str(real_file), "Target": "old"}},
                    "error": "target not found",
                },
                cfg,
                store,
            )
            handle_post_tool_use(
                {
                    "conversationId": "c-err-filter",
                    "cwd": str(repo),
                    "stepIdx": 16,
                    "lastUserInput": "Inspect compose config",
                    "toolCall": {"name": "read_file", "args": {"Path": str(real_file)}},
                },
                cfg,
                store,
            )

            captured_payloads = []

            def fake_eval(payload):
                captured_payloads.append(payload)
                return {"ok": True, "why": "", "backend": "cloud", "authoritative": True}

            with patch.object(judge, "evaluate_step", side_effect=fake_eval):
                read_ok = handle_pre_tool_use(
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
                self.assertEqual(read_ok, {"decision": "allow"})

                handle_pre_tool_use(
                    {
                        "conversationId": "c-err-filter",
                        "cwd": str(repo),
                        "lastUserInput": "Inspect compose config",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(real_file), "Target": "new"}},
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
                        "toolCall": {"name": "edit_file", "args": {"Path": str(real_file), "Target": "old"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            first = captured_payloads[0]
            self.assertFalse(any("-> err" in line for line in first["workflow_trace"]))
            self.assertNotIn("git_branch", first["grounding"])
            self.assertNotIn("repeats_failed_step", first["grounding"])
            self.assertTrue(first["grounding"]["target_exists"])

            second = captured_payloads[1]
            self.assertTrue(any("-> err" in line for line in second["workflow_trace"]))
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

    def test_tail_transcript_prefers_full_log_and_preserves_stop_hook_continuation(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_pre_tool_use, resolve_effective_prompt, tail_transcript

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            compact_tx = repo / "transcript.jsonl"
            full_tx = repo / "transcript_full.jsonl"
            full_reply = "PRVI_DEO " + ("Detaljan izvestaj sa svim izmenama. " * 25) + "KRAJNJI_ZAKLJUCAK"
            compact_tx.write_text(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "PRVI_DEO <truncated 4000 bytes>", "truncated_fields": ["content"]}) + "\n",
                encoding="utf-8",
            )
            full_tx.write_text(
                json.dumps({"step_index": 0, "type": "GENERIC", "content": "x" * 12000})
                + "\n"
                + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": full_reply})
                + "\n",
                encoding="utf-8",
            )
            tailed = tail_transcript(str(compact_tx), max_chars=4000)
            self.assertIn("PRVI_DEO", tailed)
            self.assertIn("KRAJNJI_ZAKLJUCAK", tailed)
            self.assertGreater(len(tailed), 800)
            self.assertNotIn("<truncated", tailed)

            st = store.load_session("c-stop-cont")
            st["clarified"] = True
            st["active_topic_prompt"] = "Implement feature X end to end"
            st["last_prompt_hash"] = "abc123"
            store.save_session("c-stop-cont", st)

            hook_msg = "Stop hook blocked termination: [JudgeGuard Stop] Final output was incomplete."
            inv = handle_pre_invocation(
                {"conversationId": "c-stop-cont", "cwd": str(repo), "lastUserInput": hook_msg, "invocationNum": 1},
                cfg,
                store,
            )
            self.assertEqual(inv, {})
            st_after = store.load_session("c-stop-cont")
            self.assertTrue(st_after["clarified"])
            self.assertEqual(st_after["active_topic_prompt"], "Implement feature X end to end")
            self.assertEqual(
                resolve_effective_prompt({"conversationId": "c-stop-cont", "lastUserInput": hook_msg}, st_after, store),
                "Implement feature X end to end",
            )
            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "c-stop-cont",
                        "cwd": str(repo),
                        "lastUserInput": hook_msg,
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "done.py"), "Content": "ok = 1\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "allow"})

    def test_empty_last_user_input_preserves_active_turn_state(self):
        from unittest.mock import patch
        from lib.gate import _sync_turn_state, handle_pre_invocation, handle_pre_tool_use
        from lib.logger import handle_post_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            app_file = repo / "app.py"
            app_file.write_text("x = 1\n", encoding="utf-8")
            prompt = "Refactor authentication flow in app.py"

            handle_pre_invocation(
                {"conversationId": "c-empty-turn", "cwd": str(repo), "lastUserInput": prompt, "invocationNum": 1},
                cfg,
                store,
            )
            handle_post_tool_use(
                {
                    "conversationId": "c-empty-turn",
                    "cwd": str(repo),
                    "lastUserInput": prompt,
                    "stepIdx": 1,
                    "toolCall": {"name": "ask_question", "args": {}},
                },
                cfg,
                store,
            )
            handle_post_tool_use(
                {
                    "conversationId": "c-empty-turn",
                    "cwd": str(repo),
                    "lastUserInput": prompt,
                    "stepIdx": 2,
                    "toolCall": {"name": "write_file", "args": {"Path": str(app_file), "Content": "x = 2\n"}},
                },
                cfg,
                store,
            )
            mid = store.load_session("c-empty-turn")
            mid["continuation_count"] = 1
            store.save_session("c-empty-turn", mid)
            expected_hash = mid["last_prompt_hash"]
            expected_worklog_hash = mid["worklog_started_prompt_hash"]
            self.assertTrue(expected_hash)
            self.assertTrue(expected_worklog_hash)

            handle_post_tool_use(
                {
                    "conversationId": "c-empty-turn",
                    "cwd": str(repo),
                    "lastUserInput": "",
                    "stepIdx": 3,
                    "toolCall": {"name": "read_file", "args": {"Path": str(app_file)}},
                },
                cfg,
                store,
            )
            _sync_turn_state(store, "c-empty-turn", "   \n")

            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "c-empty-turn",
                        "cwd": str(repo),
                        "lastUserInput": "",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(app_file), "Target": "x = 2"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(res, {"decision": "allow"})
            after = store.load_session("c-empty-turn")
            self.assertEqual(after["touched_files"], ["app.py"])
            self.assertTrue(after["clarified"])
            self.assertEqual(after["last_prompt_hash"], expected_hash)
            self.assertEqual(after["active_topic_prompt"], prompt)
            self.assertEqual(after["continuation_count"], 1)
            self.assertEqual(after["worklog_started_prompt_hash"], expected_worklog_hash)
            self.assertGreaterEqual(after["turn_tool_calls"], 3)

    def test_empty_last_user_input_preserves_workflow_lock_and_hard_halt(self):
        from lib.gate import _sync_turn_state, handle_pre_tool_use
        from lib.state import prompt_hash
        from lib.supervisor import lock_workflow

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup_env(tmp)
            app_file = repo / "app.py"
            app_file.write_text("x = 1\n", encoding="utf-8")
            prompt = "Update app.py carefully"

            st = store.load_session("c-empty-lock")
            st["last_prompt_hash"] = prompt_hash(prompt)
            st["active_topic_prompt"] = prompt
            st["touched_files"] = ["app.py"]
            st["turn_tool_calls"] = 2
            store.save_session("c-empty-lock", st)
            lock_workflow(store, "c-empty-lock", "gemini-3.5-flash-lite failed twice", prompt=prompt)

            synced = _sync_turn_state(store, "c-empty-lock", "")
            self.assertTrue(synced["workflow_locked"])
            self.assertEqual(synced["last_prompt_hash"], prompt_hash(prompt))
            self.assertEqual(synced["touched_files"], ["app.py"])

            synced["awaiting_answer"] = True
            store.save_session("c-empty-lock", synced)
            blocked = handle_pre_tool_use(
                {
                    "conversationId": "c-empty-lock",
                    "cwd": str(repo),
                    "lastUserInput": "",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(app_file), "Target": "x = 1"}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(blocked["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", blocked["reason"])
            self.assertTrue(store.load_session("c-empty-lock")["workflow_locked"])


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

    def test_post_tool_use_ask_question_sets_clarified_without_prompt_change(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = load_config(cwd=repo, env={"HOME": str(root), "JG_NVME_DIR": str(root / "nvme"), "JG_OPENWEBUI_ENV": str(root / "missing.env"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            same_prompt = "Fix stop transcript logic in repo"

            # PreToolUse(ask_question) alone leaves clarified=False so parallel writes cannot sneak past
            ask_pre = handle_pre_tool_use(
                {"conversationId": "c-post-clarify", "cwd": str(repo), "lastUserInput": same_prompt, "toolCall": {"name": "ask_question", "args": {}}},
                cfg,
                store,
                judge,
            )
            self.assertEqual(ask_pre, {"decision": "allow"})
            self.assertFalse(store.load_session("c-post-clarify")["clarified"])

            # Errored ask_question must NOT mark clarified=True
            handle_post_tool_use(
                {"conversationId": "c-post-clarify", "cwd": str(repo), "lastUserInput": same_prompt, "error": "cancelled", "toolCall": {"name": "ask_question", "args": {}}},
                cfg,
                store,
            )
            self.assertFalse(store.load_session("c-post-clarify")["clarified"])

            # Completed ask_question marks clarified=True even when lastUserInput is unchanged
            handle_post_tool_use(
                {"conversationId": "c-post-clarify", "cwd": str(repo), "lastUserInput": same_prompt, "toolCall": {"name": "ask_question", "args": {}}},
                cfg,
                store,
            )
            st = store.load_session("c-post-clarify")
            self.assertTrue(st["clarified"])
            self.assertFalse(st["awaiting_answer"])

            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}):
                write_ok = handle_pre_tool_use(
                    {
                        "conversationId": "c-post-clarify",
                        "cwd": str(repo),
                        "lastUserInput": same_prompt,
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "fix.py"), "Content": "x = 1\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(write_ok, {"decision": "allow"})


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
            (repo / "dirty_preexisting.txt").write_text("v2 dirty staged wip\n", encoding="utf-8")
            self._git(repo, "add", "dirty_preexisting.txt")
            (repo / "wip_untracked.txt").write_text("keep untracked\n", encoding="utf-8")
            (repo / "feature.py").write_text("def ok(): return True\n", encoding="utf-8")

            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("s3")
            st["touched_files"] = ["feature.py"]
            store.save_session("s3", st)
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "codex", "authoritative": True}):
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
            self.assertEqual(self._git(repo, "diff", "--cached", "--name-only"), "dirty_preexisting.txt")
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/feat/hooks"), self._git(repo, "rev-parse", "HEAD"))
            self.assertIn("✅ Completed", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))

            st2 = store.load_session("s3-clean")
            st2["touched_files"] = ["README.md"]
            store.save_session("s3-clean", st2)
            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "codex", "authoritative": True}):
                res_clean = handle_stop(
                    {"conversationId": "s3-clean", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Inspect README"},
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res_clean, {})

    def test_stop_after_continue_resets_continuation_count(self):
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
            st = store.load_session("s-cont-reset")
            st["continuation_count"] = 1
            store.save_session("s-cont-reset", st)
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "codex", "authoritative": True}) as ev:
                first = handle_stop(
                    {"conversationId": "s-cont-reset", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Same prompt"},
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(first, {})
                ev.assert_not_called()
                self.assertEqual(store.load_session("s-cont-reset")["continuation_count"], 0)

                second = handle_stop(
                    {"conversationId": "s-cont-reset", "cwd": str(repo), "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Same prompt"},
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(second, {})
                ev.assert_called_once()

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


class TestGuardianBridge(unittest.TestCase):
    def _guardian_available(self) -> bool:
        from lib.guardian_bridge import resolve_guardian_hooks_dir

        return (resolve_guardian_hooks_dir() / "hook_guardian.py").is_file()

    def test_sys_path_import_and_missing_dir_fallback(self):
        import os
        import sys
        from unittest.mock import patch
        from lib.guardian_bridge import load_hook_guardian_module, resolve_guardian_hooks_dir, validate

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "no_guardian_here"
            self.assertIsNone(load_hook_guardian_module(hooks_dir=missing_dir))
            self.assertEqual(
                validate("SessionStart", {"conversationId": "g-miss"}, hooks_dir=missing_dir),
                {},
            )

            sample_hooks = Path(tmp) / "custom_hooks"
            sample_hooks.mkdir()
            (sample_hooks / "hook_guardian.py").write_text(
                "def is_catastrophic_command(cmd):\n"
                "    return 'rm -rf /' in cmd\n"
                "class HookGuardian:\n"
                "    def handle(self, payload):\n"
                "        return {'injectSteps': [{'systemMessage': {'systemMessage': '[Custom Guardian ' + payload.get('hookEventName', '') + ']'}}]}\n",
                encoding="utf-8",
            )
            saved_sys_path = list(sys.path)
            saved_mod = sys.modules.get("hook_guardian")
            try:
                sys.modules.pop("hook_guardian", None)
                with patch.dict(os.environ, {"JG_GUARDIAN_HOOKS_DIR": str(sample_hooks)}):
                    mod = load_hook_guardian_module()
                    self.assertIsNotNone(mod)
                    self.assertIn(str(sample_hooks), sys.path)
                    res = validate("SessionStart", {"conversationId": "g-custom"})
                    self.assertEqual(
                        res["injectSteps"][0]["systemMessage"]["systemMessage"],
                        "[Custom Guardian SessionStart]",
                    )
            finally:
                sys.path[:] = saved_sys_path
                sys.modules.pop("hook_guardian", None)
                if saved_mod is not None:
                    sys.modules["hook_guardian"] = saved_mod

        if self._guardian_available():
            hooks_dir = resolve_guardian_hooks_dir()
            mod = load_hook_guardian_module(hooks_dir=hooks_dir)
            self.assertIsNotNone(mod)
            self.assertTrue(hasattr(mod, "HookGuardian"))

    def test_guardian_read_before_edit_missing_path_and_sudo_bypass(self):
        if not self._guardian_available():
            self.skipTest("Installed judge-guard plugin not present")
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("g-pre")
            st["clarified"] = True
            store.save_session("g-pre", st)
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "evaluate_step", return_value={"ok": True, "why": "", "backend": "ollama", "authoritative": True}) as ev:
                missing_res = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "missing.py")}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(missing_res["decision"], "deny")
                self.assertIn("non-existent path", missing_res["reason"])
                ev.assert_not_called()

                target = repo / "app.py"
                target.write_text("x = 1\n", encoding="utf-8")
                unread_res = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(target)}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(unread_res["decision"], "deny")
                self.assertIn("have not read", unread_res["reason"])
                ev.assert_not_called()

                handle_post_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                    },
                    cfg,
                    store,
                )
                read_res = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(target)}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(read_res, {"decision": "allow"})
                self.assertEqual(ev.call_count, 1)

                sudo_ok = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl restart ollama"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(sudo_ok, {"decision": "allow"})
                self.assertEqual(ev.call_count, 2)

                poker_ok = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "vladapokerpro.rs"), "Content": "fn main() {}"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(poker_ok, {"decision": "allow"})
                self.assertEqual(ev.call_count, 3)

                sudo_rm = handle_pre_tool_use(
                    {
                        "conversationId": "g-pre",
                        "cwd": str(repo),
                        "lastUserInput": "Edit config module",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo rm -rf /"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(sudo_rm["decision"], "deny")
                self.assertIn("Destructive shell pattern blocked", sudo_rm["reason"])
                self.assertEqual(ev.call_count, 3)

    def test_guardian_session_compass_loop_breaker_and_stop_verification(self):
        if not self._guardian_available():
            self.skipTest("Installed judge-guard plugin not present")
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_session_start
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)

            with patch.object(judge, "warm_ollama", return_value=True):
                start_res = handle_session_start({"conversationId": "g-flow", "cwd": str(repo)}, cfg, store, judge)
            msgs = [s["systemMessage"]["systemMessage"] for s in start_res["injectSteps"]]
            self.assertTrue(any("<JUDGEGUARD_NVME>" in m for m in msgs))
            self.assertTrue(any("Anti-Hallucination Anchor" in m for m in msgs))

            inv0 = handle_pre_invocation(
                {"conversationId": "g-flow", "cwd": str(repo), "lastUserInput": "Update handler", "invocationNum": 0},
                cfg,
                store,
            )
            inv_msgs = [s["systemMessage"]["systemMessage"] for s in inv0["injectSteps"]]
            self.assertTrue(any("<PRE_TASK_GATE>" in m for m in inv_msgs))
            self.assertTrue(any("Direction Compass" in m for m in inv_msgs))

            st = store.load_session("g-flow")
            st["clarified"] = True
            store.save_session("g-flow", st)

            for idx in (1, 2):
                handle_post_tool_use(
                    {
                        "conversationId": "g-flow",
                        "cwd": str(repo),
                        "stepIdx": idx,
                        "lastUserInput": "Update handler",
                        "error": "edit target not found",
                        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "mod.py")}},
                    },
                    cfg,
                    store,
                )

            loop_inv = handle_pre_invocation(
                {"conversationId": "g-flow", "cwd": str(repo), "lastUserInput": "Update handler", "invocationNum": 1},
                cfg,
                store,
            )
            loop_msgs = [s["systemMessage"]["systemMessage"] for s in loop_inv.get("injectSteps", [])]
            self.assertTrue(any("Loop Breaker" in m for m in loop_msgs))

            (repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
            handle_post_tool_use(
                {
                    "conversationId": "g-flow",
                    "cwd": str(repo),
                    "stepIdx": 3,
                    "lastUserInput": "Update handler",
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / "mod.py")}},
                },
                cfg,
                store,
            )
            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "cloud", "authoritative": True}) as ev:
                stop_blocked = handle_stop(
                    {
                        "conversationId": "g-flow",
                        "cwd": str(repo),
                        "executionNum": 0,
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "lastUserInput": "Update handler",
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(stop_blocked["decision"], "continue")
                self.assertIn("Verification Reminder", stop_blocked["reason"])
                ev.assert_not_called()

                handle_post_tool_use(
                    {
                        "conversationId": "g-flow",
                        "cwd": str(repo),
                        "stepIdx": 4,
                        "lastUserInput": "Update handler",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                    },
                    cfg,
                    store,
                )
                st2 = store.load_session("g-flow")
                st2["continuation_count"] = 0
                store.save_session("g-flow", st2)
                stop_ok = handle_stop(
                    {
                        "conversationId": "g-flow",
                        "cwd": str(repo),
                        "executionNum": 1,
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "lastUserInput": "Update handler",
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(stop_ok, {})
                ev.assert_called_once()

    def test_live_plugin_data_routes_telemetry_to_judge_guard_sidecar(self):
        import os
        from unittest.mock import patch
        from lib.config import DEFAULT_NVME_DIR
        from lib.guardian_bridge import _isolated_guardian_env

        with tempfile.TemporaryDirectory() as tmp:
            app_data = Path(tmp) / "app_data"
            hooks_pdata = app_data / "plugin_data" / "judgeguard-hooks"
            cfg = load_config(cwd=Path(tmp), env={"JG_NVME_DIR": str(DEFAULT_NVME_DIR)})
            with patch.dict(
                os.environ,
                {
                    "PLUGIN_DATA": str(hooks_pdata),
                    "ANTIGRAVITY_APP_DATA_DIR": str(app_data),
                },
                clear=False,
            ):
                os.environ.pop("JUDGEGUARD_TELEMETRY_DIR", None)
                with _isolated_guardian_env(cfg):
                    self.assertEqual(
                        os.environ.get("JUDGEGUARD_TELEMETRY_DIR"),
                        str(app_data / "plugin_data" / "judge-guard"),
                    )


class TestFailSafeSupervisor(unittest.TestCase):
    def _setup(self, tmp: str, *, mode: str = "cloud"):
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir(exist_ok=True)
        (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
        cfg = load_config(
            cwd=repo,
            env={
                "HOME": str(root),
                "JG_NVME_DIR": str(root / "nvme"),
                "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                "JG_API_KEYS": "k1",
                "JG_JUDGE_MODE": mode,
                "JG_OFFLINE_POLICY": "deny",
                "JG_AUTO_COMMIT": "off",
            },
        )
        store = NvmeStore(cfg.nvme_dir)
        store.init_storage()
        st = store.load_session("sup-1")
        st["clarified"] = True
        store.save_session("sup-1", st)
        judge = HybridLLMJudge(cfg)
        return repo, cfg, store, judge

    def test_primary_cloud_failure_triggers_exactly_one_deterministic_retry_and_recovers(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup(tmp, mode="cloud")
            target = repo / "app.py"
            target.write_text("print(1)\n", encoding="utf-8")
            seen_models: list[str] = []
            cloud_attempts = 0

            def fake_post(url: str, body: dict, headers: dict, timeout: float):
                nonlocal cloud_attempts
                seen_models.append(str(body.get("model")))
                cloud_attempts += 1
                if cloud_attempts == 1:
                    return 503, {"error": "upstream timeout"}
                return 200, {"choices": [{"message": {"content": '{"ok":1}'}}]}

            with patch.object(judge, "_post_json", side_effect=fake_post):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Write updated app.py",
                        "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": "print(2)\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(res, {"decision": "allow"})
            self.assertEqual(cloud_attempts, 2)
            self.assertEqual(seen_models, ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"])
            sess = store.load_session("sup-1")
            self.assertFalse(sess["workflow_locked"])
            self.assertEqual(sess["gemini_retry_count"], 0)

    def test_second_failure_triggers_hard_halt_locks_tools_and_subagents_until_user_resolves(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_invocation, handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup(tmp, mode="cloud")
            target = repo / "app.py"
            target.write_text("print(1)\n", encoding="utf-8")
            cloud_attempts = 0

            def always_fail_cloud(url: str, body: dict, headers: dict, timeout: float):
                nonlocal cloud_attempts
                cloud_attempts += 1
                return 200, {"choices": [{"message": {"content": ""}}]}

            with patch.object(judge, "_post_json", side_effect=always_fail_cloud):
                halt_res = handle_pre_tool_use(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Write updated app.py",
                        "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": "print(2)\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(cloud_attempts, 2)
            self.assertEqual(halt_res["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", halt_res["reason"])
            self.assertIn("MANDATORY: Immediately notify the user", halt_res["reason"])
            self.assertTrue(store.load_session("sup-1")["workflow_locked"])

            with patch.object(judge, "_post_json") as post_mock:
                # Downstream read_only, mutating, subagent, and blind continuation must all remain locked
                blocked_read = handle_pre_tool_use(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Inspect app.py",
                        "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                    },
                    cfg,
                    store,
                    judge,
                )
                blocked_subagent = handle_pre_tool_use(
                    {
                        "conversationId": "sub-halted",
                        "parentConversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Do subtask",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "new.py")}},
                    },
                    cfg,
                    store,
                    judge,
                )
                blocked_cont_inv = handle_pre_invocation(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "nastavi",
                        "invocationNum": 4,
                    },
                    cfg,
                    store,
                )
                blocked_cont_tool = handle_pre_tool_use(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "nastavi",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}},
                    },
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(blocked_read["decision"], "deny")
                self.assertEqual(blocked_subagent["decision"], "deny")
                self.assertEqual(blocked_cont_tool["decision"], "deny")
                self.assertIn("[JudgeGuard HARD HALT]", blocked_cont_inv["injectSteps"][0]["systemMessage"]["systemMessage"])
                post_mock.assert_not_called()

            # ask_question is allowed to alert the user, but lock remains until the user replies
            ask_res = handle_pre_tool_use(
                {
                    "conversationId": "sup-1",
                    "cwd": str(repo),
                    "lastUserInput": "nastavi",
                    "toolCall": {"name": "ask_question", "args": {"questions": []}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(ask_res, {"decision": "allow"})
            self.assertTrue(store.load_session("sup-1")["workflow_locked"])

            still_blocked = handle_pre_tool_use(
                {
                    "conversationId": "sup-1",
                    "cwd": str(repo),
                    "lastUserInput": "nastavi",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(still_blocked["decision"], "deny")

            # User replies to ask_question -> unlocks workflow and lets healthy execution resume
            with patch.object(judge, "_post_json", side_effect=lambda u, b, h, t: (200, {"choices": [{"message": {"content": '{"ok":1}'}}]})):
                unblocked = handle_pre_tool_use(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "I updated the proxy settings, please carry on",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "next.py"), "Content": "x = 1\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(unblocked, {"decision": "allow"})
            self.assertFalse(store.load_session("sup-1")["workflow_locked"])

    def test_stop_turn_error_watchdog_allows_one_rerun_then_hard_halts_and_alerts(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.gate import handle_pre_tool_use

        with tempfile.TemporaryDirectory() as tmp:
            repo, cfg, store, judge = self._setup(tmp, mode="cloud")
            with patch.object(judge, "_post_json") as net_mock:
                first_stop = handle_stop(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Analyze hooks",
                        "terminationReason": "ERROR",
                        "error": "HTTP 503 timeout from gemini-3.5-flash-lite",
                        "modelName": "gemini-3.5-flash-lite",
                    },
                    cfg,
                    store,
                    judge,
                )
                net_mock.assert_not_called()
            self.assertEqual(first_stop["decision"], "continue")
            self.assertIn("Triggering 1 supervised re-run", first_stop["reason"])
            self.assertEqual(store.load_session("sup-1")["gemini_retry_count"], 1)
            self.assertFalse(store.load_session("sup-1")["workflow_locked"])

            with patch.object(judge, "_post_json") as wd_mock:
                second_stop = handle_stop(
                    {
                        "conversationId": "sup-1",
                        "cwd": str(repo),
                        "lastUserInput": "Analyze hooks",
                        "terminationReason": "ERROR",
                        "error": "No response from gemini-3.5-flash-lite",
                        "modelName": "gemini-3.5-flash-lite",
                    },
                    cfg,
                    store,
                    judge,
                )
                wd_mock.assert_not_called()
            self.assertEqual(second_stop["decision"], "continue")
            self.assertIn("[JudgeGuard HARD HALT]", second_stop["reason"])
            self.assertIn("MANDATORY: Immediately notify the user", second_stop["reason"])
            self.assertTrue(store.load_session("sup-1")["workflow_locked"])

            third_stop = handle_stop(
                {
                    "conversationId": "sup-1",
                    "cwd": str(repo),
                    "lastUserInput": "Analyze hooks",
                    "terminationReason": "ERROR",
                    "error": "still down",
                    "modelName": "gemini-3.5-flash-lite",
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(third_stop, {})

            unlock_res = handle_pre_tool_use(
                {
                    "conversationId": "sup-1",
                    "cwd": str(repo),
                    "lastUserInput": "Popravio sam kljuc, resolved - nastavi",
                    "toolCall": {"name": "ask_question", "args": {}},
                },
                cfg,
                store,
                judge,
            )
            self.assertEqual(unlock_res, {"decision": "allow"})
            self.assertFalse(store.load_session("sup-1")["workflow_locked"])

    def test_stop_codex_failure_does_not_fallback_to_gemini_and_halts_on_second_failure(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.state import NvmeStore
        from lib.llm_judge import HybridLLMJudge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(
                cwd=repo,
                env={
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                    "JG_API_KEYS": "gemini_k1",
                    "JG_STOP_BACKEND": "codex",
                    "JG_CODEX_TERMINAL_KEY": "term_k1",
                    "JG_CODEX_TERMINAL_URL": "http://127.0.0.1:8003",
                    "JG_AUTO_COMMIT": "off",
                },
            )
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            seen_urls: list[str] = []

            def fail_codex_only(url: str, body: dict, headers: dict, timeout: float):
                seen_urls.append(url)
                return 500, {"error": "codex sandbox unavailable"}

            with patch.object(judge, "_post_json", side_effect=fail_codex_only):
                res = handle_stop(
                    {
                        "conversationId": "sup-stop-1",
                        "cwd": str(repo),
                        "lastUserInput": "Check system",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(res["decision"], "continue")
            self.assertIn("[JudgeGuard HARD HALT]", res["reason"])
            self.assertTrue(store.load_session("sup-stop-1")["workflow_locked"])
            self.assertEqual(len(seen_urls), 2)
            self.assertTrue(all("127.0.0.1:8003/execute" in u for u in seen_urls))

    def test_step_codex_failure_does_not_fallback_to_gemini_and_halts_on_second_failure(self):
        from unittest.mock import patch
        from lib.gate import handle_pre_tool_use
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(
                cwd=repo,
                env={
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                    "JG_API_KEYS": "gemini_k1",
                    "JG_CODEX_TERMINAL_KEY": "term_k1",
                    "JG_CODEX_TERMINAL_URL": "http://127.0.0.1:8003",
                    "JG_AUTO_COMMIT": "off",
                },
            )
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            st = store.load_session("sup-step-codex")
            st["clarified"] = True
            store.save_session("sup-step-codex", st)
            judge = HybridLLMJudge(cfg)
            seen_urls: list[str] = []

            def fail_codex_only(url: str, body: dict, headers: dict, timeout: float):
                seen_urls.append(url)
                return 500, {"error": "codex sandbox unavailable"}

            with patch.object(judge, "_post_json", side_effect=fail_codex_only), patch.object(judge, "_call_cloud") as cloud_mock:
                res = handle_pre_tool_use(
                    {
                        "conversationId": "sup-step-codex",
                        "cwd": str(repo),
                        "lastUserInput": "Write notes.md",
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "notes.md"), "Content": "# Hi\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(res["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", res["reason"])
            self.assertIn("codex:gpt-5.6-terra", res["reason"])
            self.assertTrue(store.load_session("sup-step-codex")["workflow_locked"])
            self.assertEqual(len(seen_urls), 2)
            self.assertTrue(all("127.0.0.1:8003/execute" in u for u in seen_urls))
            cloud_mock.assert_not_called()

    def test_stop_agy_failure_does_not_fallback_and_halts_on_second_failure(self):
        import subprocess
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.state import NvmeStore
        from lib.llm_judge import HybridLLMJudge

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(
                cwd=repo,
                env={
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                    "JG_API_KEYS": "gemini_k1",
                    "JG_CODEX_TERMINAL_KEY": "term_k1",
                    "JG_STOP_BACKEND": "agy",
                    "JG_AUTO_COMMIT": "off",
                },
            )
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            fail_proc = subprocess.CompletedProcess(["agy"], 1, stdout="", stderr="agy unavailable")
            orig_run = subprocess.run
            agy_calls: list[list[str]] = []

            def selective_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/local/bin/agy":
                    agy_calls.append(list(cmd))
                    return fail_proc
                return orig_run(cmd, *args, **kwargs)

            with patch("lib.llm_judge._resolve_agy_bin", return_value="/usr/local/bin/agy"), patch(
                "lib.llm_judge.subprocess.run", side_effect=selective_run
            ), patch.object(judge, "_post_json") as post_mock:
                res = handle_stop(
                    {
                        "conversationId": "sup-stop-agy",
                        "cwd": str(repo),
                        "lastUserInput": "Check system",
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                    },
                    cfg,
                    store,
                    judge,
                )

            self.assertEqual(res["decision"], "continue")
            self.assertIn("[JudgeGuard HARD HALT]", res["reason"])
            self.assertIn("agy:gemini-4-hydrogen-low", res["reason"])
            self.assertTrue(store.load_session("sup-stop-agy")["workflow_locked"])
            self.assertEqual(len(agy_calls), 2)
            post_mock.assert_not_called()

    def test_session_start_banner_shows_codex_default_and_agy_override(self):
        from lib.gate import handle_session_start
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_codex = load_config(cwd=root, env={"HOME": str(root), "JG_NVME_DIR": str(root / "nvme")})
            store = NvmeStore(cfg_codex.nvme_dir)
            res_codex = handle_session_start({"conversationId": "b-codex", "cwd": str(root)}, cfg_codex, store, HybridLLMJudge(cfg_codex))
            banner_codex = res_codex["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Judge=codex:gpt-5.6-terra@8003(no_fallback)+codex:gpt-5.6-terra@8003", banner_codex)
            self.assertNotIn("agy:", banner_codex)
            self.assertNotIn("gemini-3.5-flash-lite", banner_codex)

            cfg_agy = load_config(cwd=root, env={"HOME": str(root), "JG_NVME_DIR": str(root / "nvme"), "JG_JUDGE_MODE": "cloud", "JG_STOP_BACKEND": "agy"})
            res_agy = handle_session_start({"conversationId": "b-agy", "cwd": str(root)}, cfg_agy, store, HybridLLMJudge(cfg_agy))
            banner_agy = res_agy["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Judge=gemini-3.5-flash-lite(direct,no_fallback)+agy:gemini-4-hydrogen-low", banner_agy)

    def test_retry_limit_cannot_exceed_one(self):
        from lib.supervisor import consult_deterministic_watchdog

        allow1, why1 = consult_deterministic_watchdog(stage="evaluate_step", failure_reason="timeout", retry_count=0)
        allow2, why2 = consult_deterministic_watchdog(stage="evaluate_step", failure_reason="timeout", retry_count=1)
        self.assertTrue(allow1)
        self.assertIn("1/1", why1)
        self.assertFalse(allow2)
        self.assertIn("Retry limit", why2)


class TestAuditUpgrades20261221(unittest.TestCase):
    def test_no_workspace_isolation_across_config_grounding_logger_and_stop(self):
        import os
        import subprocess
        from unittest.mock import patch
        from lib.config import load_config
        from lib.gate import extract_grounding
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import extract_touched_files, handle_post_tool_use
        from lib.state import NvmeStore, resolve_workspace_cwd

        self.assertIsNone(resolve_workspace_cwd({}))
        self.assertIsNone(resolve_workspace_cwd({"cwd": "", "workspacePaths": []}))
        self.assertIsNone(resolve_workspace_cwd({"cwd": "   ", "workspacePaths": [""]}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_plugin = root / "plugin"
            fake_plugin.mkdir()
            (fake_plugin / ".judgeguard.json").write_text('{"cloud_model": "bad-override"}', encoding="utf-8")
            (fake_plugin / ".env").write_text("GEMINI_API_KEY=plugin_secret\n", encoding="utf-8")
            (fake_plugin / "WORK_LOG.md").write_text("# Plugin Log\n", encoding="utf-8")
            subprocess.run(["git", "init", str(fake_plugin)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fake_plugin), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(fake_plugin), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(fake_plugin), "add", "."], check=True)
            subprocess.run(["git", "-C", str(fake_plugin), "commit", "-m", "init"], check=True, capture_output=True)

            abs_file = root / "notes.md"
            abs_file.write_text("# Notes\n", encoding="utf-8")

            prev_cwd = os.getcwd()
            try:
                os.chdir(fake_plugin)
                cfg = load_config(cwd=None, env={"HOME": str(root), "JG_NVME_DIR": str(root / "nvme"), "JG_OPENWEBUI_ENV": str(root / "missing.env")})
                self.assertEqual(cfg.cloud_model, "gemini-3.5-flash-lite")
                self.assertEqual(cfg.api_keys, ())

                g_rel = extract_grounding(None, "edit_file", {"Path": "WORK_LOG.md"})
                self.assertEqual(g_rel, {"cwd": "", "workspace_active": False})
                self.assertNotIn("git_branch", g_rel)
                self.assertNotIn("target_path", g_rel)

                g_abs = extract_grounding(None, "edit_file", {"Path": str(abs_file)})
                self.assertFalse(g_abs["workspace_active"])
                self.assertTrue(g_abs["target_exists"])
                self.assertEqual(extract_touched_files("write_file", {"Path": "rel.py"}, None), [])
                self.assertEqual(extract_touched_files("write_file", {"Path": str(abs_file)}, None), [str(abs_file.resolve())])

                store = NvmeStore(cfg.nvme_dir)
                store.init_storage()
                judge = HybridLLMJudge(cfg)
                handle_post_tool_use(
                    {
                        "conversationId": "no-ws-1",
                        "cwd": "",
                        "workspacePaths": [],
                        "lastUserInput": "Check printer",
                        "stepIdx": 1,
                        "toolCall": {"name": "write_file", "args": {"Path": str(abs_file)}},
                    },
                    cfg,
                    store,
                )
                with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "codex", "authoritative": True}) as ev:
                    res = handle_stop(
                        {
                            "conversationId": "no-ws-1",
                            "cwd": "",
                            "workspacePaths": [],
                            "lastUserInput": "Check printer",
                            "terminationReason": "NO_TOOL_CALL",
                            "continuationActive": False,
                        },
                        cfg,
                        store,
                        judge,
                    )
                self.assertEqual(res, {})
                self.assertEqual(ev.call_args.args[0]["grounding"], {"cwd": "", "workspace_active": False})
                self.assertEqual((fake_plugin / "WORK_LOG.md").read_text(encoding="utf-8"), "# Plugin Log\n")
                commit_count = subprocess.run(["git", "-C", str(fake_plugin), "rev-list", "--count", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
                self.assertEqual(commit_count, "1")
            finally:
                os.chdir(prev_cwd)

    def test_bound_prompt_text_preserves_head_and_tail(self):
        from lib.llm_judge import bound_prompt_text, build_judge_payload

        self.assertEqual(bound_prompt_text("  short   prompt\nline2  "), "short prompt line2")
        self.assertEqual(len(bound_prompt_text("x" * 50, max_chars=12)), 12)
        tail_constraint = "DO NOT EDIT judge_guard.py; write only to /tmp/report.md"
        long_prompt = ("/audit Start checking JudgeGuard state carefully. " * 25) + tail_constraint
        self.assertGreater(len(long_prompt), 1200)
        bounded = bound_prompt_text(long_prompt, max_chars=900)
        self.assertLessEqual(len(bounded), 900)
        self.assertIn("/audit Start checking JudgeGuard", bounded)
        self.assertIn(" ... ", bounded)
        self.assertIn(tail_constraint, bounded)
        payload = build_judge_payload(long_prompt, [], {}, {})
        self.assertLessEqual(len(payload["user_prompt"]), 900)
        self.assertIn(tail_constraint, payload["user_prompt"])

    def test_substantive_slash_task_updates_topic_and_preserves_shortcut_behavior(self):
        from unittest.mock import patch
        from lib.gate import _sync_turn_state, handle_pre_tool_use, resolve_effective_prompt
        from lib.llm_judge import HybridLLMJudge
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)

            st = _sync_turn_state(store, "c-slash", "Refactor authentication middleware")
            st["clarified"] = True
            store.save_session("c-slash", st)

            # Short UI shortcut keeps previous active topic
            st_short = _sync_turn_state(store, "c-slash", "/compact")
            self.assertEqual(st_short["active_topic_prompt"], "Refactor authentication middleware")
            self.assertEqual(
                resolve_effective_prompt({"conversationId": "c-slash", "lastUserInput": "/compact"}, st_short, store),
                "Refactor authentication middleware",
            )

            # Substantive slash command replaces stale topic while still bypassing Question Gate
            new_cmd = "/implement Add Redis cache for billing invoice lookups"
            st_new = _sync_turn_state(store, "c-slash", new_cmd)
            self.assertEqual(st_new["active_topic_prompt"], new_cmd)
            self.assertEqual(
                resolve_effective_prompt({"conversationId": "c-slash", "lastUserInput": new_cmd}, st_new, store),
                new_cmd,
            )
            seen = {}
            with patch.object(judge, "evaluate_step", side_effect=lambda p: (seen.update(p), {"ok": True, "why": "", "backend": "cloud", "authoritative": True})[1]):
                res = handle_pre_tool_use(
                    {
                        "conversationId": "c-slash",
                        "cwd": str(repo),
                        "lastUserInput": new_cmd,
                        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "cache.py"), "Content": "x=1\n"}},
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(res, {"decision": "allow"})
            self.assertEqual(seen["user_prompt"], new_cmd)

    def test_safe_read_cmd_alignment_and_mutation_guards(self):
        from lib.gate import classify_tool

        for cmd in (
            "python3 -m unittest discover -s tests",
            "python3 -m py_compile lib/gate.py",
            "ruff check plugins/",
            "mypy src/",
            "node --check scripts/model_mcp.mjs",
            "node --test",
        ):
            self.assertEqual(classify_tool("run_command", {"CommandLine": cmd}), "read_only", f"Expected read_only: {cmd}")
        for cmd in (
            "ruff check --fix plugins/",
            "python3 -c 'print(1)'",
            "node -e 'console.log(1)'",
        ):
            self.assertEqual(classify_tool("run_command", {"CommandLine": cmd}), "mutating", f"Expected mutating: {cmd}")

    def test_guardian_continue_runs_codex_stop_and_reloads_fresh_retry_count(self):
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.guardian_bridge import resolve_guardian_hooks_dir
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        if not (resolve_guardian_hooks_dir() / "hook_guardian.py").is_file():
            self.skipTest("Installed judge-guard plugin not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)

            st = store.load_session("g-codex-next")
            st["clarified"] = True
            st["gemini_retry_count"] = 1
            store.save_session("g-codex-next", st)

            handle_post_tool_use(
                {
                    "conversationId": "g-codex-next",
                    "cwd": str(repo),
                    "stepIdx": 1,
                    "lastUserInput": "Fix app.py",
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / "app.py")}},
                },
                cfg,
                store,
            )
            with patch.object(judge, "evaluate_stop", return_value={"ok": True, "why": "", "backend": "codex", "authoritative": True}) as ev:
                first_stop = handle_stop(
                    {"conversationId": "g-codex-next", "cwd": str(repo), "executionNum": 0, "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Fix app.py"},
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(first_stop["decision"], "continue")
                self.assertTrue(store.load_session("g-codex-next")["guardian_continue_pending"])
                ev.assert_not_called()

                handle_post_tool_use(
                    {
                        "conversationId": "g-codex-next",
                        "cwd": str(repo),
                        "stepIdx": 2,
                        "lastUserInput": "Fix app.py",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m unittest"}},
                    },
                    cfg,
                    store,
                )
                # Antigravity sends continuationActive=True after Stop #1 continue
                second_stop = handle_stop(
                    {"conversationId": "g-codex-next", "cwd": str(repo), "executionNum": 1, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py"},
                    cfg,
                    store,
                    judge,
                )
                self.assertEqual(second_stop, {})
                ev.assert_called_once()
                after = store.load_session("g-codex-next")
                self.assertFalse(after["guardian_continue_pending"])
                self.assertEqual(after["stop_phase"], "")
                self.assertEqual(after["codex_stop_denies"], 0)
                self.assertEqual(after["gemini_retry_count"], 0)

    def test_full_guardian_codex_correction_final_verify_and_commit(self):
        import sqlite3
        import subprocess
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.guardian_bridge import resolve_guardian_hooks_dir
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        if not (resolve_guardian_hooks_dir() / "hook_guardian.py").is_file():
            self.skipTest("Installed judge-guard plugin not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "feat/lifecycle", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            tdir = root / "telemetry"
            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1", "JUDGEGUARD_TELEMETRY_DIR": str(tdir)})
            store = NvmeStore(cfg.nvme_dir, telemetry_dir=tdir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)

            st = store.load_session("full-cycle-ok")
            st["clarified"] = True
            store.save_session("full-cycle-ok", st)

            handle_post_tool_use(
                {
                    "conversationId": "full-cycle-ok",
                    "cwd": str(repo),
                    "stepIdx": 1,
                    "lastUserInput": "Fix app.py and verify",
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / "app.py")}},
                },
                cfg,
                store,
            )

            seen_traces = []

            def fake_stop(ctx):
                seen_traces.append(list(ctx["workflow_trace"]))
                if len(seen_traces) == 1:
                    return {"ok": False, "why": "Run pytest after editing app.py", "backend": "codex", "authoritative": True}
                return {"ok": True, "why": "", "backend": "codex", "authoritative": True}

            with patch.object(judge, "evaluate_stop", side_effect=fake_stop) as ev:
                # Stop #1: HookGuardian requests verification
                s1 = handle_stop(
                    {"conversationId": "full-cycle-ok", "cwd": str(repo), "executionNum": 0, "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Fix app.py and verify", "modelName": "test-model"},
                    cfg, store, judge,
                )
                self.assertEqual(s1["decision"], "continue")
                st1 = store.load_session("full-cycle-ok")
                self.assertEqual(st1["stop_phase"], "guardian_pending")
                self.assertTrue(st1["guardian_continue_pending"])
                self.assertEqual(ev.call_count, 0)

                # Stop #2 (continuationActive=True): First Codex audit denies
                s2 = handle_stop(
                    {"conversationId": "full-cycle-ok", "cwd": str(repo), "executionNum": 1, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py and verify", "modelName": "test-model"},
                    cfg, store, judge,
                )
                self.assertEqual(s2, {"decision": "continue", "reason": "[JudgeGuard Stop] Run pytest after editing app.py"})
                st2 = store.load_session("full-cycle-ok")
                self.assertEqual(st2["stop_phase"], "correction_required")
                self.assertEqual(st2["codex_stop_denies"], 1)
                self.assertFalse(st2["guardian_continue_pending"])
                self.assertEqual(ev.call_count, 1)
                self.assertNotIn("✅ Completed", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))
                self.assertEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip(), base_sha)

                # Agent performs corrective action (runs verification)
                handle_post_tool_use(
                    {
                        "conversationId": "full-cycle-ok",
                        "cwd": str(repo),
                        "stepIdx": 2,
                        "lastUserInput": "Fix app.py and verify",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m unittest"}},
                    },
                    cfg, store,
                )

                # Stop #3 (continuationActive=True): Final Codex audit checks fresh trace and approves
                s3 = handle_stop(
                    {"conversationId": "full-cycle-ok", "cwd": str(repo), "executionNum": 2, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py and verify", "modelName": "test-model"},
                    cfg, store, judge,
                )
                self.assertEqual(s3, {})
                self.assertEqual(ev.call_count, 2)
                self.assertTrue(any("python3 -m unittest" in line for line in seen_traces[1]))
                st3 = store.load_session("full-cycle-ok")
                self.assertEqual(st3["stop_phase"], "")
                self.assertEqual(st3["codex_stop_denies"], 0)
                self.assertEqual(st3["continuation_count"], 0)
                self.assertIn("✅ Completed", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))
                new_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
                self.assertNotEqual(new_sha, base_sha)

            # SQLite records STOP_CONTINUE (not DENY) for Guardian; live_events.jsonl has no duplicate Guardian DENY
            with sqlite3.connect(store.db_path) as conn:
                verdicts = conn.execute("SELECT verdict, backend FROM verdicts WHERE conversation_id = 'full-cycle-ok' ORDER BY id").fetchall()
            self.assertEqual(verdicts, [("STOP_CONTINUE", "hook_guardian"), ("DENY", "codex"), ("ALLOW", "codex")])
            ev_rows = [json.loads(line) for line in (tdir / "live_events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            codex_denies = [r for r in ev_rows if r.get("target") == "codex" and r.get("outcome") == "DENY"]
            guardian_dups = [r for r in ev_rows if r.get("target") == "hook_guardian"]
            self.assertEqual(len(codex_denies), 1)
            self.assertEqual(codex_denies[0]["goal"], "Fix app.py and verify")
            self.assertEqual(codex_denies[0]["modelName"], "test-model")
            self.assertEqual(codex_denies[0]["cwd"], str(repo))
            self.assertIsNone(codex_denies[0]["stats"])
            self.assertEqual(guardian_dups, [])

    def test_full_guardian_codex_repeated_deny_hard_halts_without_commit(self):
        import subprocess
        from unittest.mock import patch
        from lib.github_sync import handle_stop
        from lib.guardian_bridge import resolve_guardian_hooks_dir
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore

        if not (resolve_guardian_hooks_dir() / "hook_guardian.py").is_file():
            self.skipTest("Installed judge-guard plugin not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "feat/halt", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            (repo / "app.py").write_text("x = 3\n", encoding="utf-8")

            cfg = load_config(cwd=repo, env={"JG_NVME_DIR": str(root / "nvme"), "JG_API_KEYS": "k1"})
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            judge = HybridLLMJudge(cfg)
            st = store.load_session("full-cycle-halt")
            st["clarified"] = True
            store.save_session("full-cycle-halt", st)

            handle_post_tool_use(
                {
                    "conversationId": "full-cycle-halt",
                    "cwd": str(repo),
                    "stepIdx": 1,
                    "lastUserInput": "Fix app.py and verify",
                    "toolCall": {"name": "write_file", "args": {"Path": str(repo / "app.py")}},
                },
                cfg, store,
            )

            with patch.object(judge, "evaluate_stop", return_value={"ok": False, "why": "Tests still missing", "backend": "codex", "authoritative": True}) as ev:
                # Stop #1: Guardian reminder
                s1 = handle_stop({"conversationId": "full-cycle-halt", "cwd": str(repo), "executionNum": 0, "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "lastUserInput": "Fix app.py and verify"}, cfg, store, judge)
                self.assertEqual(s1["decision"], "continue")
                # Stop #2: First Codex deny -> correction_required
                s2 = handle_stop({"conversationId": "full-cycle-halt", "cwd": str(repo), "executionNum": 1, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py and verify"}, cfg, store, judge)
                self.assertIn("[JudgeGuard Stop]", s2["reason"])
                # Stop #3: Second Codex deny -> HARD HALT, no Completed, no commit
                s3 = handle_stop({"conversationId": "full-cycle-halt", "cwd": str(repo), "executionNum": 2, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py and verify"}, cfg, store, judge)
                self.assertEqual(s3["decision"], "continue")
                self.assertIn("[JudgeGuard HARD HALT]", s3["reason"])
                st3 = store.load_session("full-cycle-halt")
                self.assertTrue(st3["workflow_locked"])
                self.assertEqual(st3["stop_phase"], "halted")
                self.assertEqual(st3["codex_stop_denies"], 2)
                self.assertEqual(ev.call_count, 2)
                self.assertNotIn("✅ Completed", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))
                self.assertIn("🛑 HALTED (Stop)", (repo / "WORK_LOG.md").read_text(encoding="utf-8"))
                self.assertEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip(), base_sha)

                # Stop #4: Terminates cleanly (no infinite loop, no 3rd Codex call)
                s4 = handle_stop({"conversationId": "full-cycle-halt", "cwd": str(repo), "executionNum": 3, "terminationReason": "NO_TOOL_CALL", "continuationActive": True, "lastUserInput": "Fix app.py and verify"}, cfg, store, judge)
                self.assertEqual(s4, {})
                self.assertEqual(ev.call_count, 2)
                self.assertTrue(store.load_session("full-cycle-halt")["workflow_locked"])

    def test_verdict_telemetry_mirrors_high_signal_events_isolated(self):
        from lib.state import NvmeStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = root / "telemetry"
            store = NvmeStore(root / "nvme", telemetry_dir=tdir)
            store.record_verdict("c-mir", "write_file", "ALLOW", "ok", "cloud")
            store.record_verdict("c-mir", "edit_file", "DENY", "blocked by guardian", "hook_guardian")
            store.record_verdict("c-mir", "Stop", "STOP_CONTINUE", "run checks", "hook_guardian")
            store.record_verdict(
                "c-mir", "edit_file", "DENY", "drift detected", "cloud",
                context={"goal": "Fix auth", "modelName": "gemini-3.5-flash-lite", "cwd": "/tmp/ws"},
            )
            store.record_verdict("c-mir", "supervisor", "HALT", "failed twice", "deterministic_watchdog")

            events_file = tdir / "live_events.jsonl"
            self.assertTrue(events_file.is_file())
            rows = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([r["outcome"] for r in rows], ["DENY", "HALT"])
            self.assertEqual(rows[0]["goal"], "Fix auth")
            self.assertEqual(rows[0]["modelName"], "gemini-3.5-flash-lite")
            self.assertEqual(rows[0]["cwd"], "/tmp/ws")
            self.assertIsNone(rows[0]["stats"])
            self.assertEqual(rows[0]["source"], "sqlite_verdict")
            self.assertEqual(rows[1]["hookEvent"], "Supervisor")
            self.assertIsNone(rows[1]["goal"])
            self.assertIsNone(rows[1]["modelName"])
            self.assertIsNone(rows[1]["cwd"])
            self.assertIsNone(rows[1]["stats"])

    def test_hook_guardian_append_cmd_streak_and_path_suffix(self):
        from lib.guardian_bridge import load_hook_guardian_module, resolve_guardian_hooks_dir

        hooks_dir = resolve_guardian_hooks_dir()
        if not (hooks_dir / "hook_guardian.py").is_file():
            self.skipTest("Installed judge-guard plugin not present")
        mod = load_hook_guardian_module(hooks_dir=hooks_dir)
        guardian = mod.HookGuardian()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app").mkdir()
            (root / "lib").mkdir()
            app_cfg = root / "app" / "config.py"
            lib_cfg = root / "lib" / "config.py"
            app_cfg.write_text("A = 1\n", encoding="utf-8")
            lib_cfg.write_text("B = 2\n", encoding="utf-8")
            tx = root / "tx.jsonl"
            tx.write_text(json.dumps({"tool": "read_file", "path": str(app_cfg)}) + "\n", encoding="utf-8")

            self.assertTrue(mod._transcript_mentions_read(str(tx), mod.normalize_path(str(app_cfg))))
            self.assertFalse(mod._transcript_mentions_read(str(tx), mod.normalize_path(str(lib_cfg))))

            # Append=True on unread non-empty file must be denied
            deny_append = guardian.handle(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "hg-up",
                    "artifactDirectoryPath": str(root / "art"),
                    "cwd": str(root),
                    "toolCall": {"name": "write_file", "args": {"Path": str(lib_cfg), "Append": True, "Content": "C = 3\n"}},
                }
            )
            self.assertEqual(deny_append["decision"], "deny")

            # Two unrelated failing shell commands must NOT share a streak or trigger Loop Breaker
            guardian.handle(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "hg-up",
                    "artifactDirectoryPath": str(root / "art"),
                    "cwd": str(root),
                    "error": "exit 1",
                    "toolCall": {"id": "cmd1", "name": "run_command", "args": {"CommandLine": "ls /missing_one"}},
                }
            )
            guardian.handle(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "hg-up",
                    "artifactDirectoryPath": str(root / "art"),
                    "cwd": str(root),
                    "error": "exit 2",
                    "toolCall": {"id": "cmd2", "name": "run_command", "args": {"CommandLine": "grep foo /missing_two"}},
                }
            )
            pre_inv = guardian.handle(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "hg-up",
                    "artifactDirectoryPath": str(root / "art"),
                    "cwd": str(root),
                    "invocationNum": 1,
                    "initialNumSteps": 5,
                }
            )
            self.assertEqual(pre_inv.get("injectSteps", []), [])

    def test_gate_read_only_tools_and_codex_error_and_guardian_match(self):
        from unittest import mock
        from lib.config import load_config
        from lib.gate import classify_tool
        from lib.guardian_bridge import load_hook_guardian_module
        from lib.llm_judge import HybridLLMJudge, _extract_codex_error_message

        for tool in ("list_plugin_accounts", "search_web", "search_marketplace", "read_board"):
            self.assertEqual(classify_tool(tool, {}), "read_only", msg=tool)

        raw = (
            "WARNING: This thread is configured to ask a human for approval.\n"
            '{"type":"thread.started","thread_id":"t1"}\n'
            '{"type":"error","message":"You hit your usage limit. Try again later."}\n'
            '{"type":"turn.failed","error":{"message":"You hit your usage limit. Try again later."}}\n'
        )
        self.assertEqual(_extract_codex_error_message(raw), "You hit your usage limit. Try again later.")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(cwd=tmp, env={"JG_NVME_DIR": tmp, "JG_STOP_BACKEND": "codex", "JG_CODEX_TERMINAL_KEY": "k", "JG_CODEX_TERMINAL_URL": "http://127.0.0.1:8003"})
            judge = HybridLLMJudge(cfg)
            seen_cmds: list[str] = []

            def fake_post(url: str, body: dict, headers: dict[str, str], timeout: float):
                seen_cmds.append(str(body.get("command") or ""))
                return 200, {"status": "done", "exit_code": 1, "output": [{"data": raw}]}

            with mock.patch.object(judge, "_post_json", side_effect=fake_post):
                res = judge.evaluate_stop_codex({"user_prompt": "test"})
            self.assertFalse(res["ok"])
            self.assertIn("--ignore-user-config", seen_cmds[0])
            self.assertIn('approval_policy="never"', seen_cmds[0])
            self.assertIn("usage limit", res["why"])
            self.assertNotIn("WARNING: This thread", res["why"])

            guardian_dir = Path(__file__).resolve().parents[2] / "judge-guard" / "hooks"
            mod = load_hook_guardian_module(hooks_dir=guardian_dir)
            guardian = mod.HookGuardian()
            long_cmd = (
                "mkdir -p " + ("a" * 160) + " && cp foo bar && rm -rf /tmp/fake-workspace && ls -la"
            )
            deny = guardian.handle(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "hg-match",
                    "artifactDirectoryPath": str(Path(tmp) / "art"),
                    "cwd": tmp,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": long_cmd}},
                }
            )
            self.assertEqual(deny["decision"], "deny")
            self.assertIn("rm -rf /tmp/fake-workspace", deny["reason"])
            ev_lines = (Path(tmp) / "art" / "live_events.jsonl")
            if ev_lines.is_file():
                ev_txt = ev_lines.read_text(encoding="utf-8")
                self.assertIn("rm -rf /tmp/fake-workspace", ev_txt)

    def test_hook_guardian_preserves_last_goal_on_trivial_continuations(self):
        import os
        from unittest import mock
        from lib.guardian_bridge import load_hook_guardian_module

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tel_dir = root / "telemetry"
            art_dir = root / "art"
            guardian_dir = Path(__file__).resolve().parents[2] / "judge-guard" / "hooks"
            mod = load_hook_guardian_module(hooks_dir=guardian_dir)
            guardian = mod.HookGuardian()

            with mock.patch.dict(os.environ, {"JUDGEGUARD_TELEMETRY_DIR": str(tel_dir)}):
                res0 = guardian.handle(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "hg-goal",
                        "artifactDirectoryPath": str(art_dir),
                        "cwd": str(root),
                        "invocationNum": 0,
                        "initialNumSteps": 0,
                        "lastUserInput": "Fix auth bug in login.py",
                    }
                )
                self.assertIn("Fix auth bug in login.py", res0["injectSteps"][0]["systemMessage"]["systemMessage"])

                for idx, reply in enumerate(("nastavi", "Nastavi", "resolved", "resume", "/compact", "ok!", "rešeno"), start=1):
                    res = guardian.handle(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": "hg-goal",
                            "artifactDirectoryPath": str(art_dir),
                            "cwd": str(root),
                            "invocationNum": 0,
                            "initialNumSteps": idx * 5,
                            "lastUserInput": reply,
                        }
                    )
                    compass = res["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("Fix auth bug in login.py", compass, msg=reply)
                    self.assertNotIn(f'Current goal: "{reply}"', compass, msg=reply)

                idx_data = json.loads((tel_dir / "sessions_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_data["hg-goal"]["goal"], "Fix auth bug in login.py")

                # Direct record_event call with a trivial goal also preserves existing last_goal
                store = mod.HookStateStore({"conversationId": "hg-goal", "artifactDirectoryPath": str(art_dir), "cwd": str(root)})
                st = store.get_conv_state()
                store.record_event(
                    {"conversationId": "hg-goal", "artifactDirectoryPath": str(art_dir), "cwd": str(root)},
                    st,
                    hook_event="PreInvocation",
                    outcome="COMPASS",
                    summary="direct trivial test",
                    goal="nastavi",
                )
                self.assertEqual(store.get_conv_state()["last_goal"], "Fix auth bug in login.py")

                # Substantive prompt starting with "resume " updates last_goal
                new_goal = "resume gurni bezbedno na feat/therapist-levels-scoring"
                res_new = guardian.handle(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "hg-goal",
                        "artifactDirectoryPath": str(art_dir),
                        "cwd": str(root),
                        "invocationNum": 0,
                        "initialNumSteps": 50,
                        "lastUserInput": new_goal,
                    }
                )
                self.assertIn(new_goal, res_new["injectSteps"][0]["systemMessage"]["systemMessage"])
                idx_data = json.loads((tel_dir / "sessions_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_data["hg-goal"]["goal"], new_goal)

                # Multi-word slash command updates last_goal
                slash_goal = "/goal implement new check"
                res_slash = guardian.handle(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "hg-goal",
                        "artifactDirectoryPath": str(art_dir),
                        "cwd": str(root),
                        "invocationNum": 0,
                        "initialNumSteps": 60,
                        "lastUserInput": slash_goal,
                    }
                )
                self.assertIn(slash_goal, res_slash["injectSteps"][0]["systemMessage"]["systemMessage"])
                idx_data = json.loads((tel_dir / "sessions_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_data["hg-goal"]["goal"], slash_goal)

                events = [json.loads(line) for line in (tel_dir / "live_events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
                hg_events = [e for e in events if e["conversationId"] == "hg-goal"]
                self.assertEqual(hg_events[0]["goal"], "Fix auth bug in login.py")
                self.assertTrue(all(e["goal"] == "Fix auth bug in login.py" for e in hg_events[1:9]))
                self.assertEqual(hg_events[-2]["goal"], new_goal)
                self.assertEqual(hg_events[-1]["goal"], slash_goal)

                # Brand-new session starting with "nastavi" keeps it temporarily until substantive task arrives
                guardian.handle(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "hg-fresh",
                        "artifactDirectoryPath": str(art_dir),
                        "cwd": str(root),
                        "invocationNum": 0,
                        "initialNumSteps": 0,
                        "lastUserInput": "nastavi",
                    }
                )
                idx_data = json.loads((tel_dir / "sessions_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_data["hg-fresh"]["goal"], "nastavi")
                guardian.handle(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "hg-fresh",
                        "artifactDirectoryPath": str(art_dir),
                        "cwd": str(root),
                        "invocationNum": 0,
                        "initialNumSteps": 5,
                        "lastUserInput": "Build REST API endpoint",
                    }
                )
                idx_data = json.loads((tel_dir / "sessions_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_data["hg-fresh"]["goal"], "Build REST API endpoint")

    def test_full_evidence_trace_transcript_qa_and_secret_redaction_for_stop(self):
        from unittest.mock import patch
        from lib.gate import extract_transcript_evidence, format_evidence_target
        from lib.github_sync import handle_stop
        from lib.llm_judge import HybridLLMJudge
        from lib.logger import handle_post_tool_use
        from lib.state import NvmeStore, redact_secrets

        secret_cmd = (
            "git -C /tmp/jg-codex-only commit -m 'msg' && "
            "git -C /tmp/jg-codex-only push -u origin feat/codex-only-judges && "
            "git -C /tmp/jg-codex-only push origin HEAD:master && "
            "git -C /repo worktree remove /tmp/jg-codex-only && "
            "echo AIzaSy1234567890abcdefghij1234567890"
        )
        redacted_cmd = format_evidence_target("run_command", {"CommandLine": secret_cmd})
        self.assertIn("git -C /tmp/jg-codex-only push -u origin feat/codex-only-judges", redacted_cmd)
        self.assertIn("worktree remove /tmp/jg-codex-only", redacted_cmd)
        self.assertNotIn("AIzaSy1234567890", redacted_cmd)
        self.assertIn("[REDACTED]", redacted_cmd)
        self.assertNotIn("ghp_1234567890abcdefghij12345", redact_secrets("token=ghp_1234567890abcdefghij12345"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "WORK_LOG.md").write_text("# Log\n", encoding="utf-8")
            cfg = load_config(
                cwd=repo,
                env={
                    "HOME": str(root),
                    "JG_NVME_DIR": str(root / "nvme"),
                    "JG_OPENWEBUI_ENV": str(root / "missing.env"),
                    "JG_CODEX_TERMINAL_KEY": "term_k1",
                    "JG_AUTO_COMMIT": "off",
                },
            )
            store = NvmeStore(cfg.nvme_dir)
            store.init_storage()
            handle_post_tool_use(
                {
                    "conversationId": "ev-1",
                    "cwd": str(repo),
                    "stepIdx": 7,
                    "lastUserInput": "Fix and push",
                    "output": "548c5d4 refs/heads/master",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": secret_cmd}},
                },
                cfg,
                store,
            )
            compact = store.recent_workflow_trace("ev-1", limit=8)
            detailed = store.recent_workflow_trace("ev-1", limit=40, include_details=True)
            self.assertEqual(len(compact), 1)
            self.assertLessEqual(len(compact[0]), 200)
            self.assertIn("push -u origin feat/codex-only-judges", detailed[0])
            self.assertIn("worktree remove /tmp/jg-codex-only", detailed[0])
            self.assertIn("out=548c5d4 refs/heads/master", detailed[0])
            self.assertNotIn("AIzaSy1234567890", detailed[0])

            tx = root / "transcript_full.jsonl"
            tx_lines = [
                {"type": "USER_INPUT", "content": "Old task"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Scope?"}]}}]},
                {"type": "GENERIC", "content": "Created At: 2026-12-28\nDuration: 5s\nA1: Codex only for both PreToolUse and Stop"},
                {"type": "USER_INPUT", "content": "nastavi"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": secret_cmd}}]},
                {"type": "GENERIC", "step_index": 9, "exit_code": 0, "status": "DONE", "content": "Created At: 2026-12-28\nCompleted At: 2026-12-28\nCommand exited with code 0.\n548c5d4..HEAD -> master"},
                {"type": "PLANNER_RESPONSE", "content": "Pushed 548c5d4 and removed /tmp/jg-codex-only."},
            ]
            tx.write_text("\n".join(json.dumps(x) for x in tx_lines) + "\n", encoding="utf-8")

            ev = extract_transcript_evidence(str(tx))
            self.assertEqual(len(ev["qa_pairs"]), 1)
            self.assertIn("Codex only for both PreToolUse and Stop", ev["qa_pairs"][0]["answer"])
            self.assertEqual(len(ev["steps"]), 1)
            self.assertIn("exit=0", ev["steps"][0])
            self.assertIn("worktree remove /tmp/jg-codex-only", ev["steps"][0])
            self.assertIn("548c5d4..HEAD -> master", ev["steps"][0])
            self.assertNotIn("AIzaSy1234567890", ev["steps"][0])

            judge = HybridLLMJudge(cfg)
            seen_payload: dict = {}

            def capture_stop(payload_arg: dict):
                seen_payload.update(payload_arg)
                return {"ok": True, "why": "", "backend": "codex", "authoritative": True}

            with patch.object(judge, "evaluate_stop", side_effect=capture_stop):
                stop_res = handle_stop(
                    {
                        "conversationId": "ev-1",
                        "cwd": str(repo),
                        "lastUserInput": "Fix and push",
                        "transcriptPath": str(root / "transcript.jsonl"),
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                    },
                    cfg,
                    store,
                    judge,
                )
            self.assertEqual(stop_res, {})
            self.assertTrue(any("worktree remove /tmp/jg-codex-only" in s for s in seen_payload["workflow_trace"]))
            self.assertTrue(any("exit=0" in s for s in seen_payload["action"]["transcript_evidence"]))
            self.assertIn("Codex only for both PreToolUse and Stop", seen_payload["action"]["user_clarifications"][0]["answer"])


if __name__ == "__main__":
    unittest.main()
