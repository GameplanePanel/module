# Left 4 Dead 2

Left 4 Dead 2 dedicated server backed by [left4devops/l4d2](https://github.com/left4devops/l4d2). Matches are session-based with persistent installation, Source RCON console, and MetaMod/SourceMod plugin capability.

## Install

```sh
kubectl apply -f modules/left-4-dead-2/template.yaml
```

## Console & RCON

Remote management uses standard Source RCON on port 27015 TCP. The operator injects the password via `RCON_PASSWORD`. Authorized console users can issue `say` (broadcast), `changelevel` (map change) and `kick` (player kick).

In the Gameplane v0.7 beta, full console access (`server.view`, `console.send` and `logs.live`) lets you run this verified module's quick actions without separate grants. Blocks still apply.

The native `kick` shortcut remains console-only. Check the target in the game before acting because this command skips the live roster check.

For narrower access, a primary panel administrator can publish eligible actions individually in **Users → Server Role Library → Game Template Roles**. Assign each reviewed permission to a custom role or server member with `server.view` and its prerequisites.

The server stops cleanly by issuing the `quit` command before container shutdown.

## Ports

| Name | Port | Protocol | Advertised | Purpose |
| ---- | ---- | -------- | ---------- | ------- |
| `game` | 27015 | UDP | yes | Game traffic and Steam A2S query |
| `rcon` | 27015 | TCP | no | Source RCON administration |

## Storage

Storage is mounted at `/home/steam/l4d2-dedicated` (15 GiB default). The mount path stores the downloaded server files and campaign addons without shadowing the image entrypoint scripts in `/home/steam`.

## Sample

See [`samples/gameserver.yaml`](samples/gameserver.yaml) for a deployment example.
