"""Bridge importing judge-guard HookGuardian into judgeguard-hooks cleanly."""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import importlib.util
import os
from pathlib import Path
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


def resolve_telemetry_dir(cfg: JudgeConfig | None) -> Path | None:
    """Resolve isolated telemetry dir for judge-guard live feed (never pollutes live feed from test NVMe dirs)."""
    explicit = os.environ.get("JUDGEGUARD_TELEMETRY_DIR", "").strip()
    if explicit:
        return Path(explicit)
    if cfg is None:
        return None
    try:
        is_custom_nvme = cfg.nvme_dir.resolve() != DEFAULT_NVME_DIR.resolve()
    except OSError:
        is_custom_nvme = str(cfg.nvme_dir) != str(DEFAULT_NVME_DIR)
    if is_custom_nvme:
        return cfg.nvme_dir / "guardian_telemetry"
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    base = Path(app_data).expanduser() if app_data else (Path.home() / ".gemini" / "antigravity")
    return base / "plugin_data" / "judge-guard"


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
            target_dir = resolve_telemetry_dir(cfg)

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


def _prepare_guardian_payload(
    event: str,
    payload: dict[str, Any],
    cfg: JudgeConfig | None,
) -> dict[str, Any]:
    """Build normalized HookGuardian payload without rewriting commands."""
    guardian_payload = dict(payload)
    guardian_payload["hookEventName"] = event

    if cfg is not None and not guardian_payload.get("artifactDirectoryPath") and not guardian_payload.get("cwd"):
        try:
            if cfg.nvme_dir.resolve() != DEFAULT_NVME_DIR.resolve():
                guardian_payload["artifactDirectoryPath"] = str(cfg.nvme_dir / "guardian_state")
        except OSError:
            pass

    return guardian_payload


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

    guardian_payload = _prepare_guardian_payload(event, payload, cfg)
    with _isolated_guardian_env(cfg):
        raw_result = guardian_cls().handle(guardian_payload)

    return dict(raw_result) if isinstance(raw_result, dict) else {}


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
