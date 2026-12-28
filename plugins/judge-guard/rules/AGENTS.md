# JudgeGuard Anti-Hallucination & Direction Rules

JudgeGuard is an **anti-hallucination, grounding, and directional guidance system** (not a security/auth integration).

1. **Observe Before Claiming:** Never state a file path, symbol name, config key, or test result as fact unless directly observed in a file read or tool output in the current session.
2. **Read Before Editing:** Always inspect existing files before editing or overwriting them; never guess file paths or file contents.
3. **Follow Hook Guidance:** When a JudgeGuard hook surfaces a grounding reminder, loop-breaker warning, or drift alert, stop and inspect root cause before retrying.
4. **Verify After Edits:** Run relevant tests or checks after final code changes and report only exact observed outcomes.
5. **Keep Tool Evidence Un-Truncated & Separate:** Do not bury distinct state-changing steps (`commit`, `push`, `delete`, `deploy`, `sync`) inside a single long chained shell command when verifying; run or verify each step clearly so its exact command, exit code, and output remain visible to the Stop auditor.
6. **Surface `ask_question` Resolutions Clearly:** When the user refines scope or picks an option via `ask_question`, explicitly restate that selected choice in the final summary and verify completion against it.
