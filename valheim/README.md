# `valheim` module

Gameplane GameTemplate for Valheim dedicated servers.

## Install

```sh
kubectl apply -f modules/valheim/template.yaml
```

## Version (channel) choice

The New Server wizard's version picker offers **Stable** and **Public Test
(beta)**, which set the `PUBLIC_TEST` env. Both run the same
[`lloesche/valheim-server`](https://github.com/lloesche/valheim-server-docker)
image; the channel decides which Steam build SteamCMD installs. To pin a
specific image build, set `GameServer.spec.image` (Settings → Image override).

## Mod manager

Enable **BepInEx mods** (`BEPINEX`) when creating the server, then manage
plugins from the **Mods** tab, which takes `.zip` packages and extracts them. The mod volume mounts at
`/config/bepinex/plugins` — its own per-channel PVC, so a public-test mod set
never leaks into stable. Installs are allowed from Thunderstore and GitHub
(max 256 MiB), subject to the agent's SSRF guard. Mods only load when
`BEPINEX` is enabled.

The Mods tab's **Search registry** mode browses the
[Thunderstore Valheim community](https://thunderstore.io/c/valheim/) so you
can find and one-click install BepInEx plugins by name. **From URL** install
remains available for anything not on Thunderstore.

## Player count and idle sleep

The dashboard's player count comes from Valheim's Steam server query (A2S)
on the query port, 2457. Valheim answers it only when **List publicly**
(`SERVER_PUBLIC`) is on, the default. With it off, the server reports no
player count, and idle sleep never puts it to sleep.

## Logs (including install)

The server installs via SteamCMD on start; that output (and all runtime
logging) goes to stdout — watch it in the **Logs** tab's *Container output*
source. There is no persistent logfile, so the *Game log* toggle is not
offered.

## Console

No RCON. The **Console** tab attaches to the container (pty) and streams its output. The server reads no commands from stdin; admin commands are typed in-game (F5).

## Ports

| Name   | Port | Protocol | Advertised |
| ------ | ---- | -------- | ---------- |
| game   | 2456 | UDP      | yes        |
| game2  | 2457 | UDP      | yes        |
| game3  | 2458 | UDP      | yes        |
| status | 80   | TCP      | no         |

All three UDP game ports must be open on the client network — Steam's
discovery protocol hits all of them. `expose: NodePort` is the usual pattern
for homelab setups.

## Storage

Default PVC is 5 GiB at `/config`; world saves live under
`/config/worlds_local`. The BepInEx mod volume is a separate per-channel PVC.

## Shutdown

Valheim saves its world when it shuts down. The template gives it 120 seconds
to do so when its pod stops, node drains included
(`terminationGracePeriodSeconds`, Gameplane 0.6.4 or newer; older versions use
30 seconds). To allow more, set **Shutdown grace period** in the server's
Lifecycle settings.

## Backups

`BACKUPS=false` is the default so the Gameplane Backup CRD is the authoritative
snapshot path. A backup of the whole `/config` volume restores cleanly onto a
fresh pod.
