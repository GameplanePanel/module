# Gameplane Module Specification: Vintage Story

## 1. Purpose & Scope

- **Game**: Vintage Story
- **Module Slug**: `vintage-story`
- **Role**: Dedicated server module package for Gameplane.

---

## 2. Container Image & Architecture

- **Base Image**: `ralnoc/vintagestory`, a community image: no developer-published image was found. Pinned by digest in `template.yaml`.
- **Runtime Model**: The server files are baked into the image. amd64 only.
- **User & Execution Context**: The image starts as root and drops to 1100:1100 (`fsGroup: 1100`).

---

## 3. Network Ports & Protocols

| Name | Port | Protocol | Advertised | Purpose |
|---|---|---|---|---|
| `game` | 42420 | TCP | yes | Gameplay |
| `game-udp` | 42420 | UDP | yes | Gameplay |

---

## 4. Storage & Persistence Layout

- **Mount Path**: `/vintagestory/data`
- **Default Sizing**: `10Gi`
- **Persisted Content**: Worlds, mods, player data and logs.

---

## 5. Administration & Remote Console

- **Console**: Source RCON on 42425 from the VintageRCon mod; the operator injects the password through `VS_RCON_SERVER_CFG_PASSWORD`. The port listens on 127.0.0.1 only, which the agent in the same pod can reach, so it is not declared.
- **Player count.** The template has no automatic player query. Gameplane 0.7 or later can return an anonymous count on demand through the [delegated Server stats action](README.md#console-and-players). It requires the published `server-stats` grant, `server.view` and `players.count`. The panel verifies the argument-free `stats` command over Source RCON and withholds the raw reply.
- **Actions**: Broadcast message, Save world, List players, Set time, Kick player, Make operator, Server stats.

---

## 6. Configuration

| Field | Type | Default | Purpose |
|---|---|---|---|
| `VS_CFG_SERVER_NAME` | string (required) | `Gameplane Vintage Story` | Server name |
| `VS_CFG_SERVER_PASSWORD` | password | none | Server password |
| `VS_CFG_MAX_CLIENTS` | int | `16` | Max players |
| `VS_CFG_WELCOME_MESSAGE` | string | `Welcome {0}, may you survive well and prosper` | Welcome message |
| `VS_CFG_ENFORCE_WHITELIST` | bool | `false` | Whitelist only |
| `VS_CFG_ADVERTISE_SERVER` | bool | `false` | List publicly |
| `VS_CFG_ALLOW_PVP` | bool | `true` | Allow PvP |
| `VS_CFG_PASS_TIME_WHEN_EMPTY` | bool | `false` | Pass time when empty |

---

## 7. Lifecycle & Graceful Shutdown

- SIGTERM. The image stops the server and waits up to 30 seconds for the save. This took 1 to 2 seconds in testing. `terminationGracePeriodSeconds` is 60.
- `VS_RCON_CLIENT_CFG_SERVER_HOST=127.0.0.1` keeps the mod's web console (port 5000, default login) off the pod network. Do not remove it.
- Ready once TCP 42420 is listening.

---

## 8. References & Upstream Documentation

- https://hub.docker.com/r/ralnoc/vintagestory
- https://wiki.vintagestory.at/Special:MyLanguage/Setting_up_a_Multiplayer_Server
