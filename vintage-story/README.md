# Vintage Story

Vintage Story dedicated server backed by
[ralnoc/vintagestory](https://hub.docker.com/r/ralnoc/vintagestory).

The image contains the server files, so the version you pick is the game
version. It must match the players' version.

## Install

```sh
kubectl apply -f modules/vintage-story/template.yaml
```

## Console and players

Vintage Story has no RCON of its own. The image downloads the
[VintageRCon](https://mods.vintagestory.at/) mod at start, so the server needs
internet access. In the Console tab type commands **without** the leading
slash: `list clients`, not `/list clients`.

The mod also starts a small web console with a default password. The template
binds it to the container's own loopback address, so nobody outside the pod
can reach it.

On Gameplane 0.7 or later, a primary panel administrator can publish **Server stats**
(`quick:server-stats`) in **Users → Server Role Library → Game Template Roles**.
Assign that action with `server.view` and `players.count` to let someone
check how many players are online. Gameplane returns just the count and
capacity to that person. If it cannot read the count, the request fails.

Full console users can run the installed actions, including **List players**,
and see the game's replies. Those replies may identify players.

## Settings are rebuilt at each start

The template rebuilds `serverconfig.json` from the dashboard settings at every
start, so changes in the dashboard take effect. Edits made by hand in that file
are lost; the previous file is kept next to it as a backup.

**Whitelist only** is off by default here. The game's own default is on, which
refuses everyone who is not invited.

## Ports

| Name | Port | Protocol | Advertised | Purpose |
|---|---|---|---|---|
| `game` | 42420 | TCP | yes | Gameplay |
| `game-udp` | 42420 | UDP | yes | Gameplay |

## Stopping

SIGTERM. The image stops the server and waits up to 30 seconds for the save. This took 1 to 2 seconds in testing. `terminationGracePeriodSeconds` is 60.

## Sample

See [`samples/gameserver.yaml`](samples/gameserver.yaml) for a NodePort
deployment.
