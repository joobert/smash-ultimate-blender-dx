# Contributing to Smash Ultimate Blender Deluxe

Thanks for contributing to **Smash Ultimate Blender Deluxe** (`joobert/smash-ultimate-blender-dx`)!

---

## Branching Model

This repository uses a strict two-branch workflow:

- **`dev`** — the active development and integration branch. **All development happens here.** `dev` is always ahead of (or even with) `main`, and feeds the add-on's opt-in **Development (`dev`)** auto-updater channel.
- **`main`** — the stable release branch. **`main` is never committed to directly.** It is only ever updated by merging `dev` into `main` when cutting a stable release, and feeds the default **Stable (`main`)** auto-updater channel.

```
feature/fix branch ──(PR)──▶ dev ──(release merge)──▶ main
```

**Key rules:**
1. Always branch off `dev` — never off `main`.
2. Always target `dev` when opening a pull request. (A GitHub Action in `.github/workflows/guard-main-pr.yml` automatically blocks non-`dev` PRs targeting `main`.)
3. Never commit or push directly to `main`. Even urgent fixes land on `dev` first and are then merged from `dev` into `main`.
4. **Keep `dev` always shippable:** Incomplete or experimental multi-PR work should stay on a feature branch (or behind an opt-in toggle) until ready to merge into `dev`. That way `dev` can be merged into `main` at any time if an urgent fix needs to ship without dragging half-finished features along.

*(GitHub's default branch stays `main` so casual users clicking **Code → Download ZIP** get the Stable build, while contributors work on `dev`.)*

---

## Step-by-Step Contributor Workflow

1. **Clone and sync `dev`:**
   ```bash
   git clone https://github.com/joobert/smash-ultimate-blender-dx.git
   cd smash-ultimate-blender-dx
   git checkout dev
   git pull origin dev
   ```
   *(If working from a fork, add `upstream` pointing to `joobert/smash-ultimate-blender-dx` and keep your `dev` branch up to date with `upstream/dev`.)*

2. **Create a feature or fix branch off `dev`:**
   ```bash
   git checkout -b fix/short-description dev
   # or
   git checkout -b feat/short-description dev
   ```

3. **Make your changes** following the [Repository Layout](#repository-layout) below.

4. **Run the test suite** (see [Running Tests](#running-tests)) and verify your changes in **Blender 5.x** (Blender 5.0+ is the supported minimum).

5. **Commit and push your branch**, then open a Pull Request on GitHub with **base branch `dev`**.

---

## Release Workflow (Maintainers)

Before merging **`dev` → `main`**, complete this checklist on **`dev`**:

- [ ] **Audit merged PRs & binaries:** Confirm `git diff origin/main..HEAD -- native/bin/` has no accidental/unverified binary overwrites from fork CI runs, and verify original contributor commits/authorship are preserved.
- [ ] **Bump version in [`__init__.py`](__init__.py):** Update `bl_info['version']` so the Stable updater prompts existing users to upgrade (pre-releases before `1.0.0` use `(0, 9, x)`).
- [ ] **Add patch notes to [`CHANGELOG.md`](CHANGELOG.md):** Add a top `## <version> - YYYY-MM-DD` section (sections without a version header are never shown by the updater). Keep bullets concise and lead with the biggest changes so they fit cleanly in the 18-line **What's New** popup and 6-line sidebar summary.
- [ ] **Update [`README.md`](README.md):** Update the changelog badge version (and feature/system-requirement lines if anything user-facing changed).
- [ ] **Run tests:**
  - Byte-compile check: `python -m compileall -q __init__.py source dependencies/expy_kit tests`
  - Pure-Python suite: `python -m pytest tests -q`
  - Relevant Blender 5.x integration tests via `tests/run_blender_test.py` (and a quick interactive smoke test in Blender for UI changes).
- [ ] **Publish `dev` and merge into `main`:**
  1. Push `dev` (this also marks any merged contributor PRs against `dev` as Merged on GitHub and publishes the build to the **Development (`dev`)** updater channel).
  2. Open a release PR from **`dev` → `main`** (`.github/workflows/guard-main-pr.yml` enforces that PRs into `main` come from `dev`).
  3. Merge `dev` into `main` using a fast-forward or merge commit — **never squash-merge** `dev` into `main`, so `dev` and `main` share history cleanly and never diverge.
  4. Tag the release commit on `main` (e.g., `v0.9.2` / `v1.0.0`) and publish a GitHub Release with the changelog notes so users have permanent versioned downloads.

> **Recommended GitHub repo settings:** Protect `main` with a Branch Protection rule or Ruleset that blocks direct pushes and requires pull requests plus the `pytest` and `require-dev-source` status checks.

---

## Repository Layout

Keep the repository root clean — place code, tests, and docs in their respective domain folders:

```text
__init__.py                  # Add-on entry point, bl_info, registration
source/
  anim/                      # Animation import/export, motion list, Loop Lab, layers, retargeting, pose tools
  core/                      # Preferences, properties, data.arc reading, registration, param labels, drag-drop, workflow options
  doctor/                    # Export Doctor checks & fixes
  link/                      # Open in Ultimate Studio / Open in Blender (keep protocol.py in step with Ultimate Studio)
  model/                     # Model/mesh/material/texture/exo/flip.prc/helper-bone I/O
  rig/                       # Animation rig, IK/FK system, facial rig, components, finger sliders
  stage/                     # Stage import, lighting (.nuanmb) & camera tools
  swing/                     # Swing bone physics (.prc) & live preview
  ui/                        # Panels, toolbar, help popups, outliner/dopesheet helpers
  updater/                   # In-Blender auto-updater & changelog parser
  viewport/                  # Smash Viewport (ssbh_wgpu) engine integration
dependencies/                # Bundled third-party dependencies (ssbh_data_py, expy_kit, etc.)
native/                      # Rust crates & prebuilt binaries (Smash Viewport, Swing Physics, component math)
tests/
  <domain>/                  # Mirrors source/ domains (pure pytest tests & *_blender.py tests)
  helpers/                   # Shared test fixtures and helper modules
  fixtures/                  # Static test data (e.g. ParamLabels.csv)
  benchmarks/                # Manual performance benchmarks (not run by pytest)
  tools/                     # Manual diagnostic/profiling scripts (not run by pytest)
docs/                        # User-facing feature guides (docs/dev/ holds internal design notes)
```

> **Note:** Dev-only paths (`.github/`, `tests/`, `docs/dev/`, `docs/readme/`, `CONTRIBUTING.md`, etc.) are marked `export-ignore` in [`.gitattributes`](.gitattributes) so they are excluded from GitHub ZIP downloads and auto-updater builds.

---

## Running Tests

### 1. Byte-compile check
```bash
python -m compileall -q __init__.py source dependencies/expy_kit tests
```

### 2. Pure-Python unit tests (`pytest`)
```bash
python -m pytest tests -q
```
`tests/conftest.py` automatically skips `*_blender.py`, `tests/benchmarks/`, and `tests/tools/`.

### 3. Blender integration tests (`*_blender.py`)
Run all Blender tests:
```bash
python tests/run_blender_test.py --blender "/path/to/blender"
```
Run one or more specific tests:
```bash
python tests/run_blender_test.py --blender "/path/to/blender" tests/rig/test_ik_match_fidelity_blender.py
```
Tests that depend on local fighter assets you don't have will print a `SKIP` line and exit cleanly.

---

## Pull Request Checklist

- [ ] Branched off **`dev`** and PR targets **`dev`** (never `main`).
- [ ] Pure-Python tests (`python -m pytest tests`) pass.
- [ ] Relevant Blender integration tests (`tests/run_blender_test.py`) pass.
- [ ] New features and bug fixes include regression tests in the matching `tests/<domain>/` folder.
- [ ] Compatible with **Blender 5.0+** (Blender 5.x).
- [ ] No stray temporary files in the repo root and no hardcoded machine-specific paths.
- [ ] If modifying any Rust crate under `native/`, follow its build instructions in [`native/README.md`](native/README.md) or the crate's own `README.md`.
