# Changelog

All notable changes to this fork of Clawix (github.com/ian-aibymlsg/clawix) are recorded here.
Releases are tagged `vX.Y.Z`; tags are protected and every change goes through a pull request.

## v1.2.0 — unreleased

### Added

- Built-in Triage Desk skills `triage-enquiry` and `slack-intake` under `skills/builtin/`, with their rules kit (script, rules, policy TRI-POL-001, examples and test samples). Skills are read-only for every agent; the kit is refreshed into the workspace at the start of each run, so workspace edits never persist. Organisation settings stay in the Triage Desk workspace, not in this public repository. See `docs/TRIAGE_DESK.md`.

## v1.1.0 — 2026-12-26

### Added

- `LICENSE` (MIT). The README has always declared the MIT licence, but the file it linked to was missing.
- This changelog.

### Changed

- Browser: `playwright-core` pinned to exactly `1.66.1` (was `^1.59.1`), and the Browserless sidecar pinned to
  `ghcr.io/browserless/chromium:v2.68.0` (was `:latest`) in both compose files. Browserless supports only the
  latest five Playwright minor versions; pulling `:latest` on 2026-12-26 dropped support for 1.59 and broke
  `browser_navigate` with `browserContext.newPage: expected object, got undefined`. v2.68.0 runs Node 26.15.1,
  which includes the December 2026 Node.js security fixes.
- `clawix-pypi-proxy` memory limit raised from 512m to 1g, matching the production server, so the server runs
  with no untracked local changes.

### Upgrade notes

- Rebuild the `api` image, then `docker compose pull clawix-browser` and recreate `api` and `clawix-browser`.
- Recreate `clawix-pypi-proxy` to apply the new memory limit (it is already 1g on the production server).

## v1.0.0 — fork baseline

Unchanged copy of clawixai/clawix at commit `ab6bbc5` (21 Oct 2026). Not to be confused with the original
repository's own tag `v1.0.0` (15 Jun 2026, commit `da61c4e`).
