# Security

## Supported versions

Only the latest release gets fixes.

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's private
reporting form: **Security** tab, then **Report a vulnerability**
(https://github.com/nielspac177/agent-bridge/security/advisories/new).

I aim to answer within 14 days. This is a one-person project, so a fix may
take longer than that.

## What this tool does on your machine

- It starts other agent CLIs as subprocesses, with your user's permissions and
  your subscriptions. Whatever quota or credit those CLIs spend is yours.
- `delegate` and `loop` let another agent write files, in a git worktree
  created next to your repository. Builders run with their approval prompts
  relaxed or turned off, because nobody is there to answer them. How far that
  goes differs by CLI; the adapters in `scripts/bridge.py` show the exact
  flags.
- `review` asks an agent not to write, then checks. The check is a hash of the
  folder and its git state before and after. It does not cover
  `node_modules`, `.venv`, `venv`, `__pycache__` or `.remember`, and it does
  not cover
  files outside the reviewed folder.
- Reviewers with no read-only mode run under `sandbox-exec` on macOS, with
  writes to the reviewed folder denied. There is no such sandbox on Linux.
- Prompts, outputs and patches are kept as plain files under
  `~/.cache/agent-bridge/runs/`. Delete that folder whenever you like.
- The bridge itself makes no network calls and has no telemetry. The agent
  CLIs it starts send your prompt and the files they read to their vendors.

Treat a repository you do not trust the way you would with any coding agent:
an agent that reads hostile files can be talked into doing things.
