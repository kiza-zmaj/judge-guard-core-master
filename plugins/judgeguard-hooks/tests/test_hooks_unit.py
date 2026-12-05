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


if __name__ == "__main__":
    unittest.main()
