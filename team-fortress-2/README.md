# Team Fortress 2

Team Fortress 2 dedicated server backed by [cm2network/tf2](https://github.com/CM2Walki/TF2). Matches are session-based with persistent installation, Source RCON console, and MetaMod/SourceMod plugin capability.

## Install

```sh
kubectl apply -f modules/team-fortress-2/template.yaml
```

## Server Identity (GSLT)

To list your server in Valve's public server browser, obtain a Game Server Login Token (GSLT) for App ID `440` from [steamcommunity.com/dev/managegameservers](https://steamcommunity.com/dev/managegameservers) and supply it in `SRCDS_TOKEN`.

## Console & RCON

Remote management uses standard Source RCON on port 27015 TCP. The operator injects the password via `SRCDS_RCONPW`. Authorized console users can issue `say` (broadcast), `changelevel` (map change) and `mp_restartgame` (restart round).

In the Gameplane v0.7 beta, full console access (`server.view`, `console.send` and `logs.live`) lets you run all valid quick actions from this verified module. Blocks still apply.

For narrower access, only the exact `broadcast` definition has a bundled review. Grant `server.view` and `actions.run` for that definition to allow broadcasts without granting console access, map changes or round restarts.

A primary panel administrator can review and publish other eligible actions individually in **Users → Server Role Library → Game Template Roles**. Assign each published permission separately to a custom role or server member.

The server stops cleanly by issuing the `quit` command before container shutdown.

## Ports

| Name | Port | Protocol | Advertised | Purpose |
| ---- | ---- | -------- | ---------- | ------- |
| `game` | 27015 | UDP | yes | Game traffic & Steam A2S query |
| `rcon` | 27015 | TCP | no | Source RCON administration |
| `sourcetv` | 27020 | UDP | yes | SourceTV spectator relay |

## Storage

Storage is mounted at `/home/steam/tf-dedicated` (15 GiB default). The mount path stores the downloaded server files and maps without shadowing the image entrypoint scripts in `/home/steam`.

## Sample

See [`samples/gameserver.yaml`](samples/gameserver.yaml) for a deployment example.
