"""Runtime configuration and OpenWebUI/.env key pooling for JudgeGuard hooks."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

DEFAULT_NVME_DIR = Path("/mnt/nvme/workspaces/kizamladjanijebac/judgeguard")
DEFAULT_OPENWEBUI_ENV = Path("/home/kizamladjanijebac/OPEN-WEB-UI-NEW/.env")


@dataclass(frozen=True)
class JudgeConfig:
    """Immutable configuration resolved for a hook invocation."""

    nvme_dir: Path
    ollama_url: str
    ollama_model: str
    cloud_proxy_url: str
    cloud_direct_url: str
    cloud_model: str
    api_keys: tuple[str, ...]
    judge_mode: str
    offline_policy: str
    commit_mode: str
    auto_commit: str
    allow_push_default_branch: bool
    github_issue: int | None
    keep_alive: str
    max_tokens: int
    timeout_local: float
    timeout_cloud: float


def _split_key_list(raw: str) -> list[str]:
    """Split semicolon/comma-separated keys cleanly."""
    return [part.strip().strip("\"'") for part in re.split(r"[;,]", raw) if part.strip().strip("\"'")]


def _coerce_key_list(value: Any) -> list[str]:
    """Normalize JSON string or list api_keys values into a flat key list."""
    if isinstance(value, str):
        return _split_key_list(value)
    if isinstance(value, list):
        keys: list[str] = []
        for item in value:
            if isinstance(item, str):
                keys.extend(_split_key_list(item))
        return keys
    return []


def _dedupe_preserve(items: list[str]) -> list[str]:
    """Return unique non-empty strings while preserving original order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def parse_env_keys(env_path: Path, var_names: tuple[str, ...]) -> list[str]:
    """Extract and deduplicate API keys from selected variables in a .env file."""
    if not env_path.is_file():
        return []

    by_var: dict[str, list[str]] = {name: [] for name in var_names}
    try:
        content = env_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in by_var:
            continue
        cleaned = val.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1]
        by_var[key].extend(_split_key_list(cleaned))

    ordered: list[str] = []
    for name in var_names:
        ordered.extend(by_var[name])
    return _dedupe_preserve(ordered)


def _load_json_dict(path: Path) -> dict[str, Any]:
    """Load a JSON object file, returning an empty dict on missing or invalid JSON."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_bool(value: Any, default: bool = False) -> bool:
    """Parse boolean config values from JSON or environment strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int_or_none(value: Any) -> int | None:
    """Parse optional integer setting (e.g. github_issue)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_config(cwd: str | Path | None = None, env: Mapping[str, str] | None = None) -> JudgeConfig:
    """Resolve configuration from defaults, global/workspace JSON, .env pools, and JG_* env vars."""
    environ = os.environ if env is None else env
    work_dir = Path(cwd).expanduser() if cwd else Path.cwd()
    home_dir = Path(environ.get("HOME", str(Path.home())))

    merged: dict[str, Any] = {
        "nvme_dir": str(DEFAULT_NVME_DIR),
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "qwen2.5-coder:1.5b",
        "cloud_proxy_url": "http://127.0.0.1:8000/gemini/v1/chat/completions",
        "cloud_direct_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "cloud_model": "gemini-3.5-flash-lite",
        "judge_mode": "hybrid",
        "offline_policy": "deny",
        "commit_mode": "stop",
        "auto_commit": "optin",
        "allow_push_default_branch": False,
        "github_issue": None,
        "keep_alive": "30m",
        "max_tokens": 40,
        "timeout_local": 10.0,
        "timeout_cloud": 12.0,
    }

    merged.update(_load_json_dict(home_dir / ".gemini" / "judgeguard.json"))
    merged.update(_load_json_dict(work_dir / ".judgeguard.json"))

    env_overrides = {
        "JG_NVME_DIR": "nvme_dir",
        "JG_OLLAMA_URL": "ollama_url",
        "JG_OLLAMA_MODEL": "ollama_model",
        "JG_CLOUD_PROXY_URL": "cloud_proxy_url",
        "JG_CLOUD_DIRECT_URL": "cloud_direct_url",
        "JG_CLOUD_MODEL": "cloud_model",
        "JG_JUDGE_MODE": "judge_mode",
        "JG_OFFLINE_POLICY": "offline_policy",
        "JG_COMMIT_MODE": "commit_mode",
        "JG_AUTO_COMMIT": "auto_commit",
        "JG_ALLOW_PUSH_DEFAULT_BRANCH": "allow_push_default_branch",
        "JG_GH_ISSUE": "github_issue",
        "JG_KEEP_ALIVE": "keep_alive",
        "JG_MAX_TOKENS": "max_tokens",
        "JG_TIMEOUT_LOCAL": "timeout_local",
        "JG_TIMEOUT_CLOUD": "timeout_cloud",
    }
    for env_key, cfg_key in env_overrides.items():
        if env_key in environ and environ[env_key] != "":
            merged[cfg_key] = environ[env_key]

    owui_env_path = Path(environ.get("JG_OPENWEBUI_ENV", str(DEFAULT_OPENWEBUI_ENV))).expanduser()
    key_pool: list[str] = []
    if environ.get("JG_API_KEYS"):
        key_pool.extend(_split_key_list(environ["JG_API_KEYS"]))
    key_pool.extend(_coerce_key_list(merged.get("api_keys")))
    key_pool.extend(parse_env_keys(owui_env_path, ("OPENAI_API_KEYS", "GEMINI_API_KEYS", "GEMINI_AUDIO_API_KEY")))
    key_pool.extend(parse_env_keys(work_dir / ".env", ("GEMINI_API_KEYS", "GEMINI_API_KEY")))

    return JudgeConfig(
        nvme_dir=Path(str(merged["nvme_dir"])).expanduser(),
        ollama_url=str(merged["ollama_url"]).rstrip("/"),
        ollama_model=str(merged["ollama_model"]),
        cloud_proxy_url=str(merged["cloud_proxy_url"]),
        cloud_direct_url=str(merged["cloud_direct_url"]),
        cloud_model=str(merged["cloud_model"]),
        api_keys=tuple(_dedupe_preserve(key_pool)),
        judge_mode=str(merged["judge_mode"]).lower(),
        offline_policy=str(merged["offline_policy"]).lower(),
        commit_mode=str(merged["commit_mode"]).lower(),
        auto_commit=str(merged["auto_commit"]).lower(),
        allow_push_default_branch=_as_bool(merged["allow_push_default_branch"], False),
        github_issue=_as_int_or_none(merged.get("github_issue")),
        keep_alive=str(merged["keep_alive"]),
        max_tokens=max(8, int(merged["max_tokens"])),
        timeout_local=float(merged["timeout_local"]),
        timeout_cloud=float(merged["timeout_cloud"]),
    )
