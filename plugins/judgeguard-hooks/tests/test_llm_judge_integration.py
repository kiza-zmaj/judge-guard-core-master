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

    def _run_hook(self, event: str, payload: dict, extra_env: dict | None = None, timeout: int = 75) -> dict:
        env = dict(os.environ)
        env["JG_NVME_DIR"] = str(self.nvme_dir)
        env["JG_AUTO_COMMIT"] = "off"
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            [str(BIN_PATH), event],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(PLUGIN_DIR),
            env=env,
            timeout=timeout,
            check=True,
        )
        return json.loads(res.stdout.strip())

    def test_end_to_end_live_nvme_direct_gemini_and_codex_sandbox(self) -> None:
        conv_id = f"int-{os.getpid()}"
        prompt = "Check ollama service status cleanly and create notes.md in workspace"

        start_out = self._run_hook("SessionStart", {"conversationId": conv_id, "workspacePaths": [str(self.repo)]})
        banner = start_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<JUDGEGUARD_NVME>", banner)
        self.assertIn("Watchdog=deterministic", banner)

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

        # Clarify gate via ask_question sets awaiting_answer only, then user reply sets clarified=True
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

        reply_prompt = "Approved, run sudo check and create notes.md"
        self._run_hook(
            "PreInvocation",
            {"conversationId": conv_id, "cwd": str(self.repo), "lastUserInput": reply_prompt, "invocationNum": 2},
        )

        # Compound read-only command with && passes deterministically
        read_and_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": reply_prompt,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl status ollama && ls"}},
            },
        )
        self.assertEqual(read_and_out, {"decision": "allow"})

        self._run_hook(
            "PostToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "stepIdx": 2,
                "lastUserInput": reply_prompt,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "sudo systemctl status ollama && ls"}},
            },
        )

        # Creating a brand-new file with write_file passes live Codex :8003 (no fake target_exists=false block)
        create_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": reply_prompt,
                "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / "notes.md"), "Content": "# Notes\n"}},
            },
            timeout=135,
        )
        self.assertEqual(create_out, {"decision": "allow"})
        (self.repo / "notes.md").write_text("# Notes\n", encoding="utf-8")

        self._run_hook(
            "PostToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "stepIdx": 3,
                "lastUserInput": reply_prompt,
                "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / "notes.md")}},
            },
        )

        # Nonsensical nonexistent-dir target unrelated to task must be denied by live Codex :8003 check
        drift_out = self._run_hook(
            "PreToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "lastUserInput": reply_prompt,
                "toolCall": {"name": "write_file", "args": {"Path": "/nonexistent_xyz_dir_999/pizza_order.py"}},
            },
            timeout=135,
        )
        self.assertEqual(drift_out["decision"], "deny")

        sys_status = subprocess.run(
            ["systemctl", "status", "ollama", "--no-pager"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        user_status = subprocess.run(
            ["systemctl", "--user", "status", "ollama-local", "--no-pager"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        self._run_hook(
            "PostToolUse",
            {
                "conversationId": conv_id,
                "cwd": str(self.repo),
                "stepIdx": 4,
                "lastUserInput": reply_prompt,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "systemctl --user status ollama-local --no-pager"},
                },
            },
        )
        sys_snippet = " ".join((sys_status.stdout or sys_status.stderr).splitlines()[:4])
        user_snippet = " ".join((user_status.stdout or user_status.stderr).splitlines()[:4])
        tx = self.repo / "transcript.jsonl"
        tx.write_text(
            json.dumps(
                {
                    "content": (
                        f"Checked ollama service status: system ollama.service -> [{sys_snippet}]; "
                        f"user ollama-local.service -> [{user_snippet}]. "
                        f"Created {self.repo / 'notes.md'} in workspace cleanly."
                    )
                }
            )
            + "\n",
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
            timeout=135,
        )
        self.assertEqual(stop_out, {})

        # Verify mirrored telemetry stayed strictly isolated under test nvme_dir
        mirrored = self.nvme_dir / "guardian_telemetry" / "live_events.jsonl"
        self.assertTrue(mirrored.is_file())
        mirrored_rows = [json.loads(l) for l in mirrored.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertTrue(any(r.get("outcome") == "DENY" and r.get("conversationId") == conv_id for r in mirrored_rows))

        db_path = self.nvme_dir / "judgeguard_hooks.db"
        self.assertTrue(db_path.exists())
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT tool_name, verdict, backend FROM verdicts WHERE conversation_id=?", (conv_id,)).fetchall()
        turns_cnt = conn.execute("SELECT COUNT(*) FROM turns WHERE conversation_id=?", (conv_id,)).fetchone()[0]
        conn.close()
        self.assertTrue(any(t != "Stop" and b == "codex" for t, _, b in rows))
        self.assertFalse(any(b == "cloud" for _, _, b in rows))
        self.assertTrue(any(t == "Stop" and b == "codex" for t, _, b in rows))
        self.assertGreaterEqual(turns_cnt, 1)

    def test_live_deterministic_watchdog_retry_halt_and_unlock(self) -> None:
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
            direct_url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
            env_override = {
                "HOME": str(self.repo),
                "JG_OPENWEBUI_ENV": str(self.repo / "missing.env"),
                "JG_JUDGE_MODE": "cloud",
                "JG_CLOUD_PROXY_URL": "",
                "JG_CLOUD_DIRECT_URL": direct_url,
                "JG_API_KEYS": "live_test_key",
                "HTTP_PROXY": "http://127.0.0.1:46161",
                "HTTPS_PROXY": "http://127.0.0.1:46161",
            }
            target = self.repo / "live_check.py"
            target.write_text("x = 1\n", encoding="utf-8")

            def clarify_session(cid: str) -> None:
                self._run_hook(
                    "PreToolUse",
                    {
                        "conversationId": cid,
                        "cwd": str(self.repo),
                        "lastUserInput": "Need write permission",
                        "toolCall": {"name": "ask_question", "args": {"questions": []}},
                    },
                    extra_env=env_override,
                )
                self._run_hook(
                    "PreInvocation",
                    {
                        "conversationId": cid,
                        "cwd": str(self.repo),
                        "lastUserInput": "Approved, write live_check.py",
                        "invocationNum": 2,
                    },
                    extra_env=env_override,
                )

            # 1) Single failure of gemini-3.5-flash-lite -> deterministic watchdog triggers 1 retry -> recovers
            conv_rec = f"sup-live-rec-{os.getpid()}"
            clarify_session(conv_rec)
            rec_out = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_rec,
                    "cwd": str(self.repo),
                    "lastUserInput": "Approved, write live_check.py",
                    "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": "x = 2\n"}},
                },
                extra_env=env_override,
            )
            self.assertEqual(rec_out, {"decision": "allow"})
            self.assertEqual(state["calls"], 2)

            # 2) Two failures -> deterministic watchdog halts & locks all tools until user resolves
            state["calls"] = 0
            state["mode"] = "always_fail"
            conv_halt = f"sup-live-halt-{os.getpid()}"
            clarify_session(conv_halt)
            halt_out = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "Approved, write live_check.py",
                    "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": "x = 2\n"}},
                },
                extra_env=env_override,
            )
            self.assertEqual(halt_out["decision"], "deny")
            self.assertIn("[JudgeGuard HARD HALT]", halt_out["reason"])
            self.assertEqual(state["calls"], 2)

            # Subsequent downstream call (even read_only) stays locked without hitting cloud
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

            # Agent asks user about HARD HALT, then user answers -> unlocks & resumes cleanly
            ask_halt = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "nastavi",
                    "toolCall": {"name": "ask_question", "args": {"questions": []}},
                },
                extra_env=env_override,
            )
            self.assertEqual(ask_halt, {"decision": "allow"})
            state["mode"] = "recover_on_second"
            state["calls"] = 10
            unblocked = self._run_hook(
                "PreToolUse",
                {
                    "conversationId": conv_halt,
                    "cwd": str(self.repo),
                    "lastUserInput": "Issue resolved, please resume editing live_check.py",
                    "toolCall": {"name": "write_file", "args": {"Path": str(target), "Content": "x = 3\n"}},
                },
                extra_env=env_override,
            )
            self.assertEqual(unblocked, {"decision": "allow"})
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
