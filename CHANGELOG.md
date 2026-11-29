# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Security

- The check that a builder left the main checkout alone now compares the
  content of every file, tracked or not, plus git config and hooks. Before, an
  edit to an already-untracked file or a new hook went unnoticed.
- That check also covers what is staged, and it fails closed: if the checkout
  is too large or unreadable to compare fully, the build ends with
  `main_tree_unverified` unless `--allow-unverified-main-tree` is passed.
- Git config and hooks are compared even when the file walk is cut short.
- `review --diff` disables git filter drivers through the environment, so a
  driver whose name contains "=" can no longer slip past and run.

## [0.2.0] - 2026-11-29

### Added

- Every Cursor-hosted named backend has now been run for both review and
  build.

- `review --diff` includes staged and unstaged tracked changes against `HEAD`
  and non-ignored untracked file contents in the prompt without modifying the
  index or working tree. Appended changes are capped at `MAX_DIFF_CHARS` with
  a truncation notice; missing repositories and clean trees are refused.

- `review --diff` is limited to the chosen folder, describes binary files
  instead of pasting them, and tolerates files that are not UTF-8.
- Review results carry `verdict_adjusted`, and a new status `not_started` for
  a run that never began (program missing, or the backend stayed busy).

### Changed

- Time spent waiting for a busy backend now counts against `--timeout`.
- The before-snapshot of a review is taken when the agent actually starts, so
  changes made while waiting in the queue are not blamed on the reviewer.

### Fixed

- A lock was named after the sandbox wrapper instead of the agent.
- Run folders of two identical runs in the same second no longer collide.

### Security

- `review` refuses the resolved home directory and filesystem root before
  starting an agent, unless `--allow-home` is passed.
- Every process an agent started is killed when its run ends, including after
  a normal exit, a timeout or Ctrl-C, so nothing keeps writing after the
  read-only check.
- An "approve" that lists high or medium findings is recorded as
  `changes_requested`.
- A builder that edits the main checkout instead of its worktree is detected
  and reported as `main_tree_changed`. Builders are also told explicitly
  which folder to work in.

## [0.1.0] - 2026-11-29

First tagged version.

### Added

- `review`: a second agent reads a folder and returns a verdict and findings
  as JSON. The folder is hashed before and after, including git config, hooks
  and refs, and any change is reported.
- `delegate`: an agent does a task in a new git worktree on its own branch.
- `loop`: one agent builds, an agent from another model family reviews, and
  the builder fixes, for a bounded number of rounds.
- `doctor`, `models`, `pick-reviewer` and `--version`.
- Named backends for GLM-5.3 (OpenCode), Kimi, Gemini 4 Neon and Carbon
  (Antigravity CLI), Cursor Composer, Grok, GPT-5.6, DeepSeek, Codex, Claude
  Code, Muse and Qwen, plus `cursor-*` names for Cursor-hosted models that
  also have a direct backend.
- `<host>:<model-id>` form for any model offered by Cursor, Antigravity,
  OpenCode or Qwen.
- A macOS sandbox for reviewers that have no read-only mode of their own.
- `install.sh`, which adds the `agent-bridge` command and links the skill into
  the skills folder of each agent it finds.
- A test suite that runs against fake agents, and CI on Linux and macOS.

### Security

- Only the JSON block that ends a reviewer's answer counts as its verdict.
- A builder that exits with an error is reported as failed, even if it left
  edits behind.
- Cursor trusts a folder only when `--trust-workspace` is passed.
- The bridge's own git calls ignore user and system git config and never run
  hooks.

[Unreleased]: https://github.com/nielspac177/agent-bridge/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/nielspac177/agent-bridge/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/nielspac177/agent-bridge/releases/tag/v0.1.0
