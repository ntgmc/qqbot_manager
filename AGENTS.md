# Repository Instructions

## Command Parsing Compatibility

- Every command that accepts parameters must support an unambiguous compact form where the first separator after the command word is omitted. For example, `禁言123 10` must be equivalent to `禁言 123 10`, and `关卡难度TO-S-1` must be equivalent to `关卡难度 TO-S-1`.
- Apply compact matching consistently across every command entry point and plugin. Do not limit it to a specific command category, target type, or parser implementation.
- Commands that accept no parameters must continue to require an exact match. Preserve explicit ambiguity guards so ordinary text or longer non-command words, such as `状态123` or `难度排行榜`, do not trigger commands.
- Compact matching only removes an unambiguous separator. Do not silently reinterpret ambiguous concatenated arguments or remove additional separators that are required to distinguish nested subcommands and their parameters.

## Member Target Syntax

- Every group command that accepts a QQ member target must accept either decimal QQ numbers or `@成员` mentions. QQ-number and mention forms are equivalent in managed groups, management-group cross-group commands, and other group command entry points unless a platform limitation makes one form impossible.
- Commands that support batch operations accept either comma-separated QQ numbers, such as `123,456`, or one or more `@成员` mentions. Do not mix QQ numbers and mentions in the same command, and reject duplicate targets.
- Commands that are defined as single-target operations must continue to require exactly one QQ number or one `@成员` mention.
- Preserve trailing arguments such as mute duration, count, or reason after resolving all targets.
- Keep help text, usage examples, validation errors, and README documentation consistent by showing single targets as `<QQ号|@成员>` and batch-capable targets as `<QQ号|@成员> [更多目标]`.

## Command Parsing Tests

- When adding or changing a parameterized command, test both the spaced and compact forms and include a non-command ambiguity case.
- When adding or changing a member-target command, test both QQ-number and mention forms. For batch-capable commands, also test multiple QQ numbers, multiple mentions, mixed-form rejection, and duplicate-target rejection.

## Command Help Coverage

- Every new or changed user-facing command or alias must update the central help command inventory and category mapping in the same change.
- Keep help usage, descriptions, permissions, scope, aliases, and availability conditions consistent with the actual command behavior.
- Add or update tests proving the command appears for authorized roles, is hidden from unauthorized roles, and belongs to a visible help category.

## Plugin Versioning

- The root `project.version` in `pyproject.toml` is the collection version; keep its project entry in `uv.lock` synchronized. Each first-party plugin has its own version in `PLUGIN_VERSIONS` in `plugins/versions.py`.
- `bot_core` owns `plugins/bot_core/`, the platform-neutral `framework/`, and the shared Web frontend in `frontend/`. Update the `bot_core` version for code or behavior changes in these locations. Shared infrastructure and Web changes alone do not require a `manager_suite` version bump; update business plugin versions only when their own code or behavior changes.
- Business plugins must declare `require("plugins.bot_core")` before importing shared modules. Keep `bot_core` out of group-level plugin switches. Shared modules must not import business plugins eagerly; import business handlers only at integration call sites.
- Every change to plugin code or behavior must update the affected plugin version and the collection version in the same change. Changes affecting multiple plugins must update every affected plugin. Documentation-only and test-only changes do not require a version bump.
- Choose the version increment based on the highest-impact change included:
  - Increment the major version for incompatible API changes, major architectural changes, or removed functionality, for example `1.0.0` -> `2.0.0`.
  - Increment the minor version for backward-compatible new functionality or deprecations, for example `1.0.0` -> `1.1.0`.
  - Increment the patch version for backward-compatible fixes, including bug fixes and security patches, for example `1.0.0` -> `1.0.1`.
- Increment the collection version according to the highest-impact plugin or collection-wide change in the release.
- When incrementing the major version, reset the minor and patch versions to zero. When incrementing the minor version, reset the patch version to zero.
- During initial development (`0.y.z`), the API may remain unstable and version increments may be handled flexibly. The first stable release must start at `1.0.0`.
- Do not report a plugin change as complete until all required plugin and collection version updates are included.
