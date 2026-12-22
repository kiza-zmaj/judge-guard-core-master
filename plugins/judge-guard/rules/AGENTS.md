# JudgeGuard Anti-Hallucination & Direction Rules

JudgeGuard is an **anti-hallucination, grounding, and directional guidance system** (not a security/auth integration).

1. **Observe Before Claiming:** Never state a file path, symbol name, config key, or test result as fact unless directly observed in a file read or tool output in the current session.
2. **Read Before Editing:** Always inspect existing files before editing or overwriting them; never guess file paths or file contents.
3. **Follow Hook Guidance:** When a JudgeGuard hook surfaces a grounding reminder, loop-breaker warning, or drift alert, stop and inspect root cause before retrying.
4. **Verify After Edits:** Run relevant tests or checks after final code changes and report only exact observed outcomes.
