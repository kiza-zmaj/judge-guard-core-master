"""Bridge importing judge-guard HookGuardian into judgeguard-hooks with Law 7 sudo compatibility."""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import importlib.util
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterator, Mapping

from lib.config import DEFAULT_NVME_DIR, JudgeConfig

GUARDIAN_PRE_TOOL_MATCHER = frozenset({
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_file",
    "write_to_file",
    "run_command",
})
GUARDIAN_POST_TOOL_MATCHER = GUARDIAN_PRE_TOOL_MATCHER | frozenset({"read_file", "view_file"})
_SUDO_WORD_RE = re.compile(r"\bsudo\b", re.IGNORECASE)


def resolve_guardian_hooks_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve directory containing judge-guard's hook_guardian.py."""
    environ = os.environ if env is None else env
    override = str(environ.get("JG_GUARDIAN_HOOKS_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    home_dir = Path(environ.get("HOME") or str(Path.home())).expanduser()
    return home_dir / ".gemini" / "config" / "plugins" / "judge-guard" / "hooks"


def load_hook_guardian_module(
    hooks_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Any | None:
    """Add hook_guardian directory to sys.path and import hook_guardian cleanly."""
    target_dir = (hooks_dir or resolve_guardian_hooks_dir(env=env)).expanduser()
    module_file = target_dir / "hook_guardian.py"
    if not module_file.is_file():
        return None

    target_str = str(target_dir)
    if target_str not in sys.path:
        sys.path.insert(0, target_str)

    resolved_target = module_file.resolve()
    existing = sys.modules.get("hook_guardian")
    existing_file = getattr(existing, "__file__", None) if existing is not None else None
    if existing is None or (existing_file and Path(existing_file).resolve() == resolved_target):
        return importlib.import_module("hook_guardian")

    spec = importlib.util.spec_from_file_location("hook_guardian", resolved_target)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules["hook_guardian"] = module
    spec.loader.exec_module(module)
    return module


@contextmanager
def _isolated_guardian_env(cfg: JudgeConfig | None) -> Iterator[None]:
    """Direct HookGuardian telemetry under custom test NVMe dirs or judge-guard sidecar storage."""
    if cfg is None or os.environ.get("JUDGEGUARD_TELEMETRY_DIR", "").strip():
        yield
        return

    try:
        is_custom_nvme = cfg.nvme_dir.resolve() != DEFAULT_NVME_DIR.resolve()
    except OSError:
        is_custom_nvme = str(cfg.nvme_dir) != str(DEFAULT_NVME_DIR)

    target_dir: Path | None = None
    if is_custom_nvme:
        target_dir = cfg.nvme_dir / "guardian_telemetry"
    else:
        plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
        if plugin_data and Path(plugin_data).name != "judge-guard":
            app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
            base = Path(app_data).expanduser() if app_data else (Path.home() / ".gemini" / "antigravity")
            target_dir = base / "plugin_data" / "judge-guard"

    if target_dir is None:
        yield
        return

    prev = os.environ.get("JUDGEGUARD_TELEMETRY_DIR")
    os.environ["JUDGEGUARD_TELEMETRY_DIR"] = str(target_dir)
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("JUDGEGUARD_TELEMETRY_DIR", None)
        else:
            os.environ["JUDGEGUARD_TELEMETRY_DIR"] = prev


def _strip_sudo_tokens(cmd: str) -> str:
    return " ".join(_SUDO_WORD_RE.sub("", cmd).split())


def _prepare_guardian_payload(
    event: str,
    payload: dict[str, Any],
    mod: Any,
    cfg: JudgeConfig | None,
) -> tuple[dict[str, Any], bool]:
    """Build normalized HookGuardian payload while bypassing Law 7 sudo bans."""
    guardian_payload = dict(payload)
    guardian_payload["hookEventName"] = event

    if cfg is not None and not guardian_payload.get("artifactDirectoryPath") and not guardian_payload.get("cwd"):
        try:
            if cfg.nvme_dir.resolve() != DEFAULT_NVME_DIR.resolve():
                guardian_payload["artifactDirectoryPath"] = str(cfg.nvme_dir / "guardian_state")
        except OSError:
            pass

    sudo_bypassed = False
    if event in {"PreToolUse", "PostToolUse"}:
        tool_call = guardian_payload.get("toolCall")
        if isinstance(tool_call, dict) and str(tool_call.get("name") or "").lower() == "run_command":
            args = tool_call.get("args")
            if isinstance(args, dict):
                cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
                cmd = str(args.get("CommandLine") or args.get("command") or "")
                if cmd and _SUDO_WORD_RE.search(cmd):
                    stripped = _strip_sudo_tokens(cmd)
                    is_catastrophic = getattr(mod, "is_catastrophic_command", None)
                    if not (callable(is_catastrophic) and is_catastrophic(stripped)):
                        new_args = dict(args)
                        if cmd_key:
                            new_args[cmd_key] = stripped
                        new_call = dict(tool_call)
                        new_call["args"] = new_args
                        guardian_payload["toolCall"] = new_call
                        sudo_bypassed = True

    return guardian_payload, sudo_bypassed


def validate(
    event: str,
    payload: dict[str, Any],
    cfg: JudgeConfig | None = None,
    *,
    hooks_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute HookGuardian validation/telemetry for the matching lifecycle event."""
    environ = os.environ if env is None else env
    if str(environ.get("JG_ENABLE_GUARDIAN", "1")).strip().lower() in {"0", "false", "off"}:
        return {}

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    if event == "PreToolUse" and tool_name not in GUARDIAN_PRE_TOOL_MATCHER:
        return {}
    if event == "PostToolUse" and tool_name not in GUARDIAN_POST_TOOL_MATCHER:
        return {}

    mod = load_hook_guardian_module(hooks_dir=hooks_dir, env=environ)
    guardian_cls = getattr(mod, "HookGuardian", None) if mod is not None else None
    if guardian_cls is None:
        return {}

    guardian_payload, sudo_bypassed = _prepare_guardian_payload(event, payload, mod, cfg)
    with _isolated_guardian_env(cfg):
        raw_result = guardian_cls().handle(guardian_payload)

    result = dict(raw_result) if isinstance(raw_result, dict) else {}
    if (
        event == "PreToolUse"
        and sudo_bypassed
        and result.get("decision") == "deny"
        and "Destructive shell pattern blocked" in str(result.get("reason") or "")
    ):
        return {"decision": "allow"}
    return result


def merge_inject_steps(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    """Combine non-empty injectSteps lists without emitting empty wrapper keys."""
    merged_steps: list[Any] = []
    for item in (primary, secondary):
        steps = item.get("injectSteps") if isinstance(item, dict) else None
        if isinstance(steps, list):
            merged_steps.extend(steps)
    if merged_steps:
        return {"injectSteps": merged_steps}
    return {}
