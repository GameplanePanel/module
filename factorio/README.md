# Factorio (Headless)

Factorio headless server backed by the community-official
[factoriotools/factorio](https://github.com/factoriotools/factorio-docker)
image. The game ships **inside the image** (no steamcmd), so first boot only
generates the map. Saves, config, and mods all live under `/factorio` on the
server volume.

## Version picker

The image tag *is* the game version:

| Entry | Tag | Use when |
|---|---|---|
| Stable channel | `stable` | default; follows Factorio stable |
| Experimental channel | `latest` | newest experimental builds |
| 2.1.25 (pinned) | `stable-2.1.25` | freeze the game version at the current stable |
| 2.0.77 (pinned) | `stable-2.0.77` | stay on Factorio 2.0 |

Each entry keeps its own mods volume, so channel switches never mix mod
sets. The pinned entries carry `gameVersion` (`"2.1"` and `"2.0"`), which
filters the mod portal browser to compatible mods; the moving channels show
the full portal.

## Server settings

`server-settings.json` is rendered by the operator from the wizard fields
(name, description, game password, max players, public visibility, autosave
interval) on **every pod start** — edit them in the Settings tab and
restart. Anything not covered by the wizard (tags, admin list, upload
limits…) can be edited via the Files tab under `config/`; unknown keys fall
back to Factorio defaults.

> Public matchmaking (`PUBLIC`) requires your factorio.com `username` +
> `token` inside `server-settings.json`. The wizard deliberately doesn't
> collect those — add them via the Files tab if you want the server listed.

## Console and RCON

The image generates its own RCON password file
(`/factorio/config/rconpw`), and the agent reads it (`rcon.protocol: source`,
port 27015, `rcon.passwordFile`). The Console tab attaches to **container
stdin** (pty). RCON powers the players list and the actions: save game, kick,
ban, unban and mute.

On Gameplane 0.7 or later, a primary panel administrator can publish **Kick player**
(`quick:kick-player`) under **Users → Server Role Library → Game Template Roles**.
Assign the reviewed action with `server.view`, `players.kick` and
`players.roster`. A delegate who shares it needs those permissions too.
Gameplane checks the online roster again before sending a delegated kick.
If the server cannot verify the player, the kick is unavailable.

Full console access lets you run all five installed shortcuts and see
the live game replies. Check the player name before using one. A Block on
Kick also stops the Kick shortcut.

- No quiesce. Factorio **autosaves** (interval is a wizard field) and **saves
  on graceful shutdown**, and the stop sequence runs `/server-save`.

## Mods

The Mods tab manages `.zip` mods in `/factorio/mods` (Factorio loads zips
directly — no extraction) and **browses the official mod portal** in-app,
filtered to the pinned entry's game version.

Portal downloads require *your own* factorio.com credentials — the panel
never stores them. Picking a file hands you to the from-URL form with the
portal URL prefilled; append `?username=YOU&token=TOKEN` (token from
[factorio.com/profile](https://factorio.com/profile)). GitHub-hosted mods
install directly, and local zips can be uploaded in the Mods tab. Set
`UPDATE_MODS_ON_START` if you want mods synced to the game version at boot.

## Sample

See [`samples/gameserver.yaml`](samples/gameserver.yaml) for a NodePort
deployment on the stable channel.
