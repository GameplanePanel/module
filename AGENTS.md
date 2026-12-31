# module — AI assistant guide

This repository holds the official game modules (OCI game templates) of [GameplanePanel/Gameplane](https://github.com/GameplanePanel/Gameplane), checked out there as the `modules/` submodule. It is content plus two tools: one folder per game, `validate.py` (preflight checks and `--pin`) and `build.sh` (pushes bundles with `oras`). Default branch: `master`. What a module folder holds: [`README.md`](README.md).

## How it fits into Gameplane

- **Template rules live in Gameplane:** the GameTemplate CRD (`operator/api/v1alpha1/gametemplate_types.go`), the `gp-module` CLI (`gp-module validate` is the offline check) and `docs/module-authoring.md`. `.schema/gametemplate.schema.json` is generated there (`make module-schema`) and committed here.
- **CI** is `.github/workflows/validate.yml`: `validate.py` checks every template against the real image config of each image it declares, plus the `test-*.sh`/`test-*.py` checks, the dev container build and `i18n-check` for modules with `locales/`. `gp-module` and `i18n-check` are built from the Gameplane commit pinned in `GAMEPLANE_REF`. `code-health.yaml` is the shared duplicate-code check.
- **Pins:** default images are pinned by digest. `refresh-pins.yml` re-resolves them weekly, bumps the patch version of each module it changes, and opens its own PR; don't open pin refresh PRs by hand unless asked.
- **Release notes:** every version needs a note in the module's `changelog.yaml`, newest first; `validate.py` fails without one. Mark it `important: true` only when the reader must act or can lose data or something that worked.
- **Shipping:** bundles reach installs only through Gameplane's release tag or its republish workflow. Installs only pick up a changed template when `version` in `module.yaml` changes, so a change that must reach existing installs bumps it and `spec.version` in `template.yaml` together (patch for pins, minor when version entries are added); `validate.py` only checks that the two match. After a PR here merges, bump the `modules` pointer in Gameplane (`git add modules`) in a Gameplane PR, with a `changelog/unreleased/` entry when users will notice the change.

## Rules

Gameplane's [`AGENTS.md`](https://github.com/GameplanePanel/Gameplane/blob/master/AGENTS.md) core rules apply here. The ones that matter most in this repository:

- **Images:** use the official public game server image when one exists; a custom image only when none works.
- **No icons:** no module ships an `icon.png`.
- **Join tests:** a module's join test that cannot run is skipped, never withdrawn.
- **CI verifies:** locally only compile checks (`python3 -m py_compile validate.py`, `bash -n build.sh`); never run the test scripts locally.
- **Fix, don't silence:** never loosen a `validate.py` rule or skip a module to get green; fix the template.
- **Tests:** never delete or weaken a test without the maintainer's explicit sign-off; fix the module or the tool.
- **Git:** signed commits (`git commit -s`), conventional prefixes (`feat:`, `fix:`, `chore:`, `docs:` …), one branch per unit of work, never amend pushed commits; delete the branch after merge.
