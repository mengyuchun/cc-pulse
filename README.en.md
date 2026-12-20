# CC-Pulse

[![CI](https://github.com/mengyuchun/cc-pulse/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mengyuchun/cc-pulse/actions/workflows/ci.yml)

[中文](README.md) · [CLI reference (Chinese)](docs/cli-reference.md) · [MIT](LICENSE)

CC-Pulse checks whether a model can answer a random arithmetic question, not just whether the endpoint returns HTTP 200. It also detects environment overrides, measures streaming latency and compares providers.

## Quick start

Download the Windows, macOS or Linux binary from [GitHub Releases](https://github.com/mengyuchun/cc-pulse/releases). Run it in a terminal without arguments to open the menu. Key input is hidden. On Windows you can also double-click the `.exe`.

With Python 3.10+, run `python cc-pulse.pyz` or install from the source directory with `python -m pip install .`. CC-Pulse uses only the standard library. The examples use the installed command. From a checkout, you can substitute `uvx --from . cc-pulse`.

Check local settings first. `--no-db` skips the cc-switch database. This check sends no network requests.

```bash
cc-pulse env-check --no-db
```

Check an endpoint and inspect a model. Replace the URL and model ID with your own. `MY_RELAY_KEY` is the name of an existing environment variable, not the key itself. Providers may charge for these requests.

```bash
cc-pulse check --base-url https://relay.example.com --api-key-env MY_RELAY_KEY
cc-pulse inspect --base-url https://relay.example.com --api-key-env MY_RELAY_KEY   --model claude-sonnet-4-5 --format card
```

`--format card` produces a redacted Markdown summary. Protocol fields, token counts and the presence of a thinking signature can help diagnose unexpected responses. They do not prove model identity.

## Commands

| Command | Purpose |
|---|---|
| `env-check` | Compare environment variables with local settings |
| `check` | Test providers with fallback across configured model tiers |
| `inspect` | Check text, streaming, reasoning and tool calls. Use `--compare` to compare results. |
| `list-models` | List models and optionally test each with `--probe` |
| `trend` | Summarize success rates and latency from `~/.cc-pulse/probe_history.jsonl` |

Without an explicit endpoint, CC-Pulse opens `cc-switch.db` read-only. If the default database is absent or you pass `--no-db`, it reads `~/.cc-pulse/providers.toml`, Claude Code and Codex settings. When looking up providers, `check` exits with code 2 if the specified `--db` path does not exist. It does not follow HTTP redirects to avoid forwarding credentials. Logs and error summaries are redacted.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Checks passed or were not needed |
| 1 | Partial failure, incorrect answer or result below `--alert-threshold` |
| 2 | Configuration or argument error, or an `env-check` conflict |
| 3 | All `check` or `inspect` targets failed |

## Tests

```bash
just test-all
just lint
just lint-docs
just lint-docs-counts
```
