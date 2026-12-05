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


if __name__ == "__main__":
    unittest.main()
