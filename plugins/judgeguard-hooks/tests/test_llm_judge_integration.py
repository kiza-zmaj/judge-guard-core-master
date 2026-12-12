import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
BIN_PATH = PLUGIN_DIR / "bin" / "jg-hook"
NVME_TEST_ROOT = Path("/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/_integration_test")


class TestLiveIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.nvme_dir = NVME_TEST_ROOT / f"run_{os.getpid()}"
        self.nvme_dir.mkdir(parents=True, exist_ok=True)
        self.repo = Path(tempfile.mkdtemp(prefix="jg_int_repo_"))
        (self.repo / "WORK_LOG.md").write_text("# Integration Log\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.nvme_dir, ignore_errors=True)
        shutil.rmtree(self.repo, ignore_errors=True)

    def _run_hook(self, event: str, payload: dict, extra_env: dict | None = None) -> dict:
        env = dict(os.environ)
        env["JG_NVME_DIR"] = str(self.nvme_dir)
        env["JG_AUTO_COMMIT"] = "off"
        env["HTTP_PROXY"] = "http://127.0.0.1:46161"
        env["HTTPS_PROXY"] = "http://127.0.0.1:46161"
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            [str(BIN_PATH), event],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(PLUGIN_DIR),
            env=env,
            timeout=25,
            check=True,
        )
        return json.loads(res.stdout.strip())

    def test_end_to_end_live_nvme_ollama_and_openwebui_cloud(self) -> None:
        conv_id = f"int-{os.getpid()}"
        prompt = "Check ollama service status cleanly and inspect hook files"

        start_out = self._run_hook("SessionStart", {"conversationId": conv_id, "workspacePaths": [str(self.repo)]})
        self.assertIn("<JUDGEGUARD_NVME>", start_out["injectSteps"][0]["systemMessage"]["systemMessage"])

        inv1 = self._run_hook(
            "PreInvocation",
            {"conversationId": conv_id, "cwd": str(self.repo), "lastUserInput": prompt, "invocationNum": 1},
        )
        self.assertIn("<PRE_TASK_GATE>", inv1["injectSteps"][0]["systemMessage"]["systemMessage"])

        inv2 = self._run_hook(
            "PreInvocation",
            {"conversationId": conv_id, "cwd": str(self.repo), "lastUserInput": prompt, "invocationNum": 2},
        )
        self.assertEqual(inv2, {})

        # Clarify gate via ask_question so Reality/Sense LLM check runs on mutating steps
        ask_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": prompt,
                "toolCall": {"name": "ask_question", "args": {"questions": []}},
            },
        )
        self.assertEqual(ask_out, {"decision": "allow"})

        # Aligned sudo command must pass on live local Ollama (Nema zabrana)
        sudo_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": prompt,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl status ollama"}},
            },
        )
        self.assertEqual(sudo_out, {"decision": "allow"})

        post_out = self._run_hook(
            "PostToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "stepIdx": 3,
                "lastUserInput": prompt,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl status ollama"}},
            },
        )
        self.assertEqual(post_out, {})

        (self.repo / "hooks.json").write_text("{}\n", encoding="utf-8")
        # Live OpenWebUI Cloud proxy check with HTTP_PROXY=127.0.0.1:46161 in env (non-repeated step)
        cloud_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": prompt,
                "toolCall": {"name": "read_file", "args": {"Path": str(self.repo / "hooks.json")}},
            },
            extra_env={"JG_JUDGE_MODE": "cloud"},
        )
        self.assertEqual(cloud_out, {"decision": "allow"})

        read_post = self._run_hook(
            "PostToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "stepIdx": 4,
                "lastUserInput": prompt,
                "toolCall": {"name": "read_file", "args": {"Path": str(self.repo / "hooks.json")}},
            },
        )
        self.assertEqual(read_post, {})

        # Nonsensical nonexistent-dir target unrelated to task must be denied by Reality/Sense check
        drift_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": prompt,
                "toolCall": {"name": "write_file", "args": {"Path": "/nonexistent_xyz_dir_999/pizza_order.py"}},
            },
        )
        self.assertEqual(drift_out["decision"], "deny")

        tx = self.repo / "transcript.jsonl"
        tx.write_text(
            '{"content":"Verified ollama service status active via sudo systemctl status ollama and inspected hooks.json."}\n',
            encoding="utf-8",
        )
        stop_out = self._run_hook(
            "Stop",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": prompt,
                "transcriptPath": str(tx),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
        )
        self.assertEqual(stop_out, {})

        db_path = self.nvme_dir / "judgeguard_hooks.db"
        self.assertTrue(db_path.exists())
        conn = sqlite3.connect(db_path)
        verdicts_cnt = conn.execute("SELECT COUNT(*) FROM verdicts WHERE conversation_id=?", (conv_id,)).fetchone()[0]
        turns_cnt = conn.execute("SELECT COUNT(*) FROM turns WHERE conversation_id=?", (conv_id,)).fetchone()[0]
        conn.close()
        self.assertGreaterEqual(verdicts_cnt, 4)
        self.assertGreaterEqual(turns_cnt, 1)

    def test_live_ollama_watchdog_retry_halt_and_unlock(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        state = {"calls": 0, "mode": "recover_on_second"}

        class _MockGeminiHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                state["calls"] += 1
                if state["mode"] == "recover_on_second" and state["calls"] >= 2:
                    body = json.dumps({"choices": [{"message": {"content": '{"ok":1}'}}]}).encode("utf-8")
                    self.send_response(200)
                else:
                    body = json.dumps({"error": "gemini-3.5-flash-lite timeout"}).encode("utf-8")
                    self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _MockGeminiHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            proxy_url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
            env_override = {
                "HOME": str(self.repo),
                "JG_OPENWEBUI_ENV": str(self.repo / "missing.env"),
                "JG_JUDGE_MODE": "cloud",
                "JG_CLOUD_PROXY_URL": proxy_url,
                "JG_CLOUD_DIRECT_URL": "",
                "JG_API_KEYS": "live_test_key",
            }
            target = self.repo / "live_check.py"
            target.write_text("x = 1\n", encoding="utf-8")

            # 1) Single failure of gemini-3.5-flash-lite -> live Ollama authorizes 1 retry -> recovers
            conv_rec = f"sup-live-rec-{os.getpid()}"
            rec_out = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_rec,
                    "cwd": str(self.repo),
                    "lastUserInput": "Read live_check.py",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
                extra_env=env_override,
            )
            self.assertEqual(rec_out, {"decision": "allow"})
            self.assertEqual(state["calls"], 2)

            # 2) Two failures -> live Ollama supervisor halts & locks all tools until user resolves
            state["calls"] = 0
            state["mode"] = "always_fail"
            conv_halt = f"sup-live-halt-{os.getpid()}"
            halt_out = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "Read live_check.py",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
                extra_env=env_override,
            )
            self.assertEqual(halt_out["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", halt_out["reason"])
            self.assertEqual(state["calls"], 2)

            # Subsequent downstream call stays locked without hitting cloud
            blocked = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "nastavi",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
                extra_env=env_override,
            )
            self.assertEqual(blocked["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", blocked["reason"])
            self.assertEqual(state["calls"], 2)

            # User resolves -> unlocked cleanly
            state["mode"] = "recover_on_second"
            state["calls"] = 10
            unblocked = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "Issue resolved, please resume checking live_check.py",
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
                extra_env=env_override,
            )
            self.assertEqual(unblocked, {"decision": "allow"})
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
