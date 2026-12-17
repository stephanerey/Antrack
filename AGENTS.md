# Repository Guidelines - Antrack (Antenna Noise Tracker)

## Project Overview
Antrack is a Python 3.12 desktop app (PyQt5 + qasync) for antenna tracking.

## Project Structure & Module Organization
- `pyproject.toml` metadata, dependencies, `antrack` entry point.
- `src/antrack/` main package: `core/` (hardware I/O), `gui/` (Qt UI), `tracking/` (tracking logic), `threading_utils/`, `utils/`.
- `config/settings.json` repo-local configuration file (override with `--settings` or `ANTRACK_CONFIG_PATH`). Legacy `settings.txt` is a migration source.
- `src/data/` assets (ephemeris `*.bsp`, TLEs `*.tle`, catalogs `*.csv`).
- `tests/` pytest tests; `logs/` runtime logs; `docs/` docs.

## Build, Install, and Run
### Environment
- Python 3.12.x only
- Windows target; keep paths neutral

### Commands (PowerShell)
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip setuptools wheel
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

```powershell
antrack
# Alternative:
python -m antrack.main
```

```powershell
python -m pytest -q
```

## Coding Style & Import Rules
- Use 4-space indentation, `snake_case` for modules/functions, `CamelCase` for classes.
- Internal imports must be absolute under `antrack`; do not rely on `PYTHONPATH`.

## Path, Data, and Configuration
- Build paths via `pathlib.Path`; never assume the current working directory.
- Keep profile defaults in the existing loaders and the installer template. Avoid hard-coded IPs, ports, or device IDs in new consumers.
- Large files under `src/data/` must never be auto-downloaded or overwritten without explicit user intent.

## Testing Guidelines
- Use pytest; name tests `test_*.py` under `tests/`.
- Run a manual UI smoke test for GUI changes.

## Refactoring Guidelines
- Refactoring must be incremental, behavior-preserving, and validated by manual UI tests.

## Qt & Threading Rules
- Qt widgets must only be created and accessed from the main thread.
- Worker threads must communicate with the GUI via signals/slots only.

## Commit & Pull Request Guidelines
- If this folder is part of a parent Git repo, follow its commit and PR standards.
- Include a clear summary and how-to-test notes in PRs or change descriptions.

## Context Rules (Cost Control)
- Do not read or paste entire directories or do a full repo review without asking.
- Before reading a file over 1000 lines, ask and propose a targeted `rg` first.
- Open at most 5 files per iteration; if more is needed, propose a staged plan.
- Avoid: `cat` on large files, global `git diff`, raw log dumps.
- Prefer: `rg "pattern" -n`, then open only relevant files.
- Summarize long outputs; suggest `/compact` if context grows long.

<!-- AURORA_SR_PACK_START -->
## SR Method 4.1

- Load `docs/codex/SR_BOOTSTRAP.md` only for a non-trivial mutation, a multi-lot run or a resume. Simple questions and local edits do not require the full method.
- Use `docs/codex/SR_ROUTES.json` to load only the procedure triggered by the task. Re-evaluate routes only when a new fact changes the scope.
- When the user explicitly requires validation before mutation, wait for that validation. One validation covers the bounded pass; do not add micro-gates while scope and safety remain unchanged.
- Do not create a failing test or red gate on purpose. Verify the final result with the least expensive evidence that covers the risk.
- Roll back only an activated runtime that is genuinely degraded and has a verified recovery candidate.
- In `core` knowledge mode, do not load or call MCP. In `nexus_kg` mode, follow `docs/codex/MCP_POLICY.yaml` and use only resolved, allowed capabilities.
- Store task state only when continuity is useful. Prefer one compact `task_state.yaml`; legacy contracts remain readable but are not required for new V4.1 tasks.
- Keep raw logs and large artifacts outside model context; inject bounded summaries and stable paths.
<!-- AURORA_SR_PACK_END -->
