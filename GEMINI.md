# Agent Guidelines for Python & Web Quality — colab-manager

This document defines the engineering, security, and code quality standards for
the **`colab-manager`** repository. These rules MUST be followed by all AI
coding agents and contributors.

## Project Architecture

`colab-manager` is a standalone FastAPI service and web dashboard for managing
Google Colab runtimes (via `google-colab-cli`), SSH tunnels, local TCP proxies,
Ollama health checks, idle auto-stop, keep-alive loops, interactive PTY web
terminals, and SQLite usage history.

Layer boundaries under `app/`:

- `app/core/`: Runtime configuration (`Settings`, `PresetConfig`, `PresetsStore`
  with PyYAML + Pydantic validation) and authentication/session security
  (constant-time API key checks, HMAC-signed `HttpOnly` cookies, optional Google
  OAuth2).
- `app/domain/`: Pure domain models, enums (`SessionStatus`), and value objects
  with zero FastAPI or I/O dependencies.
- `app/infra/`: External boundary adapters — `CliColabClient` (wrapping
  `google-colab-cli` via `SubprocessCommandRunner`), `proxy.py` (`asyncio` TCP
  proxy with `touch()` activity tracking), `health.py` (`httpx` health probes),
  and `sqlite_repo.py` (standard-library `sqlite3` persistence).
- `app/services/`: Orchestration (`ColabManagerService` lifecycle, state
  reconciliation, background monitor, SSE pub/sub) and PTY terminal bridge
  (`terminal.py`).
- `app/api/`: FastAPI HTTP routers (`routes.py`), WebSocket endpoints
  (`ws.py`), and Pydantic request/response schemas (`schemas.py`).
- `app/web/static/`: Zero-build frontend (`index.html`, `styles.css`, `app.js`)
  using Vanilla JS, Tailwind CSS, SSE live updates, and `xterm.js`.

## Core Engineering Principles

- Keep `app/domain/` and pure parsing/validation logic decoupled from FastAPI,
  network I/O, and subprocess calls so they remain deterministic and trivially
  testable.
- Prefer `asyncio` primitives (`create_subprocess_exec`, `asyncio.start_server`,
  `asyncio.Lock`, `asyncio.Event`) and avoid blocking the event loop with
  synchronous I/O or `time.sleep`.
- Reuse existing abstractions (`CommandRunner`, `ColabClient`,
  `OllamaHealthChecker`, `PresetsStore`, `SQLiteRepository`) instead of
  bypassing them with ad-hoc calls.
- Keep `colab-manager` 100% client-agnostic and standalone; never hardcode
  client-specific application names, presets, or assumptions.
- Use `httpx` with explicit timeouts for HTTP probes and OAuth2/API calls.
- Use `logging` (`logger.info`, `logger.warning`, `logger.error`) instead of
  `print`.

## Code Style and Formatting

- **MUST** follow PEP 8 and Ruff rules configured in `pyproject.toml`
  (`E`, `F`, `W`, `I`, `UP`, `B`, `SIM`; target Python 3.12+; line length 100).
- **MUST** use 4 spaces for indentation (never tabs).
- **MUST** use meaningful, descriptive variable and function names (`snake_case`
  for functions/variables, `PascalCase` for classes, `UPPER_CASE` for
  constants).
- **NEVER** use emoji or unicode symbols emulating emoji in Python code or logs.
- **MUST** include Google-style docstrings for all public functions, classes,
  and methods (documenting `Args:`, `Returns:`, and `Raises:` where relevant).
- **MUST** use type hints on all function signatures (`T | None` union syntax)
  and avoid `Any` unless strictly required at an external boundary.

## Error Handling & Resource Safety

- **NEVER** silently swallow exceptions without logging or explicit
  `contextlib.suppress(...)` on expected cleanup paths.
- **NEVER** use bare `except:` clauses; catch specific exception types.
- **MUST** guarantee cleanup of subprocesses, PTY file descriptors, `asyncio`
  TCP servers/tasks, SSH control sockets, and SQLite connections via `try/finally`
  or context managers.
- **MUST** use atomic file writes (temp file + `fsync` + `os.replace`) when
  persisting `presets.yaml` or configuration files.

## Security (Tokens, Subprocesses, and Input Validation)

- **NEVER** store secrets, API keys, OAuth client secrets, HMAC secrets, or
  personal emails in code or tracked files. Keep them in `.env` (documented
  with placeholders in `.env.example`) and ensure `.env` stays in `.gitignore`.
- **NEVER** log API keys, bearer tokens, session cookies, or OAuth secrets.
- **MUST** compare secrets/tokens/HMAC signatures using `secrets.compare_digest`
  or `hmac.compare_digest`.
- **MUST** prefer HTTP headers (`Authorization: Bearer`, `X-API-Key`) and
  `HttpOnly` signed cookies over URL query parameters for authentication.
- **NEVER** pass untrusted strings to `shell=True`. Always invoke subprocesses
  via argument lists (`create_subprocess_exec`) and validate session names,
  preset IDs, and model identifiers against strict allowlist regexes
  (`SESSION_NAME_RE`, `PRESET_ID_RE`, `OLLAMA_MODEL_RE`).
- Validate WebSocket origins/auth before accepting or streaming PTY output.

## Frontend (`app/web/static/`)

- Keep the UI self-contained in Vanilla JS + HTML/CSS without adding a Node.js
  build pipeline unless explicitly requested.
- Avoid XSS: use `textContent` or safe DOM construction instead of injecting
  untrusted strings via `innerHTML`.
- Preserve user focus, scroll position, and text selection across SSE updates.

## Testing & Verification

- **MUST** write unit and/or integration tests under `tests/unit/` and
  `tests/integration/` using `pytest` and `pytest-asyncio`.
- **MUST** fake or mock external dependencies (`google-colab-cli`, SSH,
  Ollama HTTP endpoints, Google OAuth2) using `tests/fakes.py` or `httpx` mocks.
- Follow the Arrange-Act-Assert pattern and never commit commented-out tests or
  debug statements.

## Before Committing

- [ ] All tests pass (`.venv/bin/pytest -q`)
- [ ] Linter and formatter pass (`.venv/bin/ruff check .` and `.venv/bin/ruff format --check .`)
- [ ] `presets.yaml` validates cleanly against `PresetConfig`
- [ ] `.env`, `data/manager.db`, and credentials remain untracked
- [ ] `README.md` and `.env.example` stay aligned with env vars, endpoints, and presets
