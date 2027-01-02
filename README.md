# Gameplane modules

OCI game templates for Gameplane. Each `<name>/` folder holds `module.yaml`,
`template.yaml` and `README.md`, most also `specs.md` and `samples/`, and some
`locales/`.
No module ships an icon. `build.sh push` publishes them; `validate.py`
preflight-checks them in CI (see `.github/workflows/validate.yml` for every
check that runs).

Modules use the official public game server image when one exists, and a
custom image only when none works. Default images are pinned by digest:
`python3 validate.py --pin` re-resolves them and bumps the patch version of each
module whose pin moved (installs only pick up a changed template when the
version changes), and the weekly `refresh image pins` workflow opens a PR with
whatever moved.

Use the [Minecraft Proxy module](minecraft-proxy/) to route Minecraft Java
players to backend servers through Velocity, Waterfall, or BungeeCord.

## Mixed-architecture clusters

Squad, The Isle, Mount & Blade II: Bannerlord, Nuclear Option, ARK: Survival
Evolved, Conan Exiles, Unturned and Vintage Story pin Linux amd64 images. Their templates require an amd64 game worker.
Before installing these revisions, upgrade the GameTemplate CRD and operator to
a release that supports `spec.requiredNodeArchitecture`. This also applies when
installing a template directly with `kubectl apply`, which bypasses the module
version check.

Existing module digests retain their original placement rules. Until you
upgrade those templates, set `spec.nodeSelector` on the affected GameServers
to include `kubernetes.io/arch: amd64` and ensure the selected worker can mount
the game's persistent volumes.

## Restricted workloads

Since Gameplane 0.7.1 the default is `podSecurity.enforceRestricted: auto`.
These templates set no `security.runAsUser`, so their games run as the image's
default user, which is often root inside the container: 7 Days to Die, ARK:
Survival Evolved, Arma Reforger, Conan Exiles, Core Keeper, DayZ, Don't Starve
Together, Enshrouded, Factorio, Garry's Mod, Minecraft Bedrock, Palworld, Rust,
Satisfactory, Terraria, tModLoader, Unturned, V Rising, Valheim and Vintage
Story. The other templates run under the Restricted profile.

With `podSecurity.enforceRestricted: true` (the default in 0.7.0), Gameplane
refuses the games above unless `security.runAsUser` and `security.fsGroup` are
both positive. If the image works as that user, set
`spec.security.runAsUser.value` and `spec.security.fsGroup.value` on the
GameServer. The Palworld and ARK: Survival Evolved images must start as root,
so leave their user unset. See the Gameplane
[security guide](https://github.com/GameplanePanel/Gameplane/blob/master/docs/security.md#pod-security).

## Translations

A module can ship translations in `<name>/locales/<tag>.json` (flat JSON,
message id to ICU message).

- `locales/en.json` is the English reference. It is generated, never
  hand-written: `gp-module i18n extract <name>`. It is not pushed to the registry.
- To add a language, copy `en.json` to `locales/<tag>.json` (a valid language
  tag such as `de` or `pt-BR`), translate the values, keep the placeholders,
  then run `gp-module i18n stamp <name>` to record the source hashes.
- `build.sh push` adds one layer per `locales/<tag>.json` (except `en.json`).
- CI runs `i18n-check --module` on every module with a `locales/` folder: ids
  must match the template, placeholders must match English, and `en.json`
  must not drift from the template.
