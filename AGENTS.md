# Repository Instructions

## Command Parsing Compatibility

- Every command that accepts parameters must support an unambiguous compact form where the first separator after the command word is omitted. For example, `禁言123 10` must be equivalent to `禁言 123 10`, and `关卡难度TO-S-1` must be equivalent to `关卡难度 TO-S-1`.
- Apply compact matching consistently across every command entry point and plugin. Do not limit it to a specific command category, target type, or parser implementation.
- Commands that accept no parameters must continue to require an exact match. Preserve explicit ambiguity guards so ordinary text or longer non-command words, such as `状态123` or `难度排行榜`, do not trigger commands.
- Compact matching only removes an unambiguous separator. Do not silently reinterpret ambiguous concatenated arguments or remove additional separators that are required to distinguish nested subcommands and their parameters.

## Member Target Syntax

- Every group command that accepts a QQ member target must accept either a decimal QQ number or exactly one `@成员` mention by default.
- QQ numbers and mentions are equivalent target forms in managed groups, management-group cross-group commands, and other group command entry points unless a platform limitation makes one form impossible.
- Reject multiple target mentions and reject commands that provide both a QQ number and an `@成员` target. Preserve trailing arguments such as mute duration, count, or reason after resolving the target.
- Keep help text, usage examples, validation errors, and README documentation consistent by showing the target as `<QQ号|@成员>`.

## Command Parsing Tests

- When adding or changing a parameterized command, test both the spaced and compact forms and include a non-command ambiguity case.
- When adding or changing a member-target command, test both QQ-number and single-mention forms, plus conflicting and multiple-target rejection where applicable.
