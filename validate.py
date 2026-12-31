#!/usr/bin/env python3
"""Gameplane module preflight validator.

Checks every <name>/template.yaml against the ACTUAL OCI image
config of the image(s) it declares (the top-level `spec.image` fallback
plus every `spec.versions[].image` entry), and fails the build on bug
classes that have shipped broken before. Four modules were once authored
and merged without ever being launched against a real cluster; each broke
for a reason that is statically visible in the image's own OCI config:

  1. ARK: Survival Ascended — image has no ENTRYPOINT and its CMD is
     `/bin/bash`. With no TTY that's a non-interactive shell that reads
     EOF on stdin and exits 0 instantly; the pod restart-loops forever
     with an empty log. Fix: `spec.command` must be set whenever an
     image relies on its default CMD being a bare interactive shell.

  2. Project Zomboid — the image is rootless (uid 10000, not the 1000
     its own README claimed). Running it as root, then as the wrong
     non-root uid, both failed. Fix: when the image's own `User` is
     non-root, `spec.security.runAsUser` must be set to match.

  3. Project Zomboid, again — setting `runAsUser` explicitly does not
     give the container the `$HOME` it would have gotten from the
     image's own `USER` directive. SteamCMD then resolved `$HOME/Steam`
     to `//Steam` and died. Fix: whenever the template sets
     `runAsUser`, and the image doesn't bake a `HOME` env var, the
     template must declare one itself.

  4. Garry's Mod / Project Zomboid / 7 Days to Die — `storage.mountPath`
     mounted an empty PVC directly over baked-in image content (the
     directory holding the game's own entrypoint script), so the
     container couldn't even exec. Fix: mountPath must never shadow the
     image's own launcher.

Also checked, cheaply and statically: the declared image actually exists
(three modules once shipped with fabricated image references), default
images are pinned by digest, `rcon.protocol` is one the agent implements
(RCON_PROTOCOLS), `capabilities.mods.loaders` is only meaningful alongside
a non-empty `spec.versions` catalog, credential-shaped config fields are
`type: password`, the template and module versions match, and the
`spec.security.risky` notes are well formed.

## Design notes on severity (why some checks are WARN, not ERROR)

Every rule below started from a literal reading of the bug report above.
Two were deliberately calibrated DOWN after hand-verifying them against
the four already-fixed modules turned up a false positive:

- Rule 3 (`runAsUser` needs `HOME`) fires as ERROR only when the image
  shows a SteamCMD-shaped signal (an env var or a WorkingDir/Entrypoint/
  Cmd path mentioning "steam"), and WARN otherwise. Verified case: ARK's
  own image (mschnitzer/asa-linux-server) sets `runAsUser: 25000` with
  no baked HOME and no template HOME override, which a literal reading
  would flag — but ARK's `start_server` script (read from the image's
  own GitHub source) never references `$HOME` at all; it hardcodes
  `STEAM_COMPAT_DATA_PATH`/`STEAM_COMPAT_CLIENT_INSTALL_PATH` instead,
  the same substitution SteamCMD-based images use `$HOME` for. Flagging
  it as ERROR would fail CI for a module that has shipped and works.

- Rule 4 (mountPath vs. WorkingDir) treats "mountPath equals the image's
  bare WorkingDir" as WARN, and reserves ERROR for "mountPath is (or is
  an ancestor of) the image's actual Entrypoint/Cmd executable path" —
  the literal repro of the historical bug (mounting over the directory
  that holds entrypoint.sh). Verified case: ARK's WorkingDir is
  `/home/gameserver`, exactly equal to its mountPath — a literal
  equality check would flag it — but the image bakes nothing there at
  build time (a single KIWI-built layer with no COPY of game files;
  everything is fetched by SteamCMD into that empty directory at
  runtime), so mounting a PVC there is exactly correct and is the
  documented, working design. minecraft-java has the identical shape
  (WorkingDir == mountPath == `/data`, also the image's own declared
  Volume) and is likewise fine. The real historical bug (PZ's original
  mountPath of `/home/steam`, see git history) is caught by the
  Entrypoint/Cmd-prefix ERROR check instead, since `/home/steam` is
  literally the parent directory of that image's `entrypoint.sh`.

Both calibrations are documented at the point of use below, with the
verification evidence repeated so a future reader doesn't have to
re-derive it.

## Network resilience

Every image lookup goes through `_curl_json` or `_curl_headers`, which
never raise on a network-level failure (DNS, timeout, connection reset)
or on a non-2xx HTTP status — they return a tagged failure dict
(`_failure`) instead. A registry that can't be reached, or one that
hands out no anonymous pull token (it needs credentials this script
never holds), is reported as a WARN and skipped, never a hard failure —
only a confirmed problem (e.g. a 404: the repository or tag genuinely
doesn't exist) is an ERROR. This means a transient network blip in CI
degrades the run to "couldn't verify", never a spurious red build.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - CI installs pyyaml explicitly
    sys.stderr.write(
        "error: PyYAML is required (`pip install pyyaml`) to run validate.py\n"
    )
    sys.exit(2)

ERROR = "ERROR"
WARN = "WARN"

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
    ]
)

CURL_TIMEOUT_SECS = 15

# Wire protocols the agent's rcon package actually implements. Keep in sync with
# the GameTemplate CRD's rcon.protocol enum and agent/internal/rcon/. A protocol
# listed here but not implemented lets a module ship a console that never
# connects, so this list is deliberately conservative.
RCON_PROTOCOLS = (
    "source",
    "telnet",
    "websocket",
    "battleye",
    "satisfactory",
    "palworld",
    "nuclearoption",
    "rest",
    "cli",
    "none",
)


@dataclass
class Finding:
    level: str
    rule: str
    message: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.level:5s} [{self.rule}] {self.message}"


# --------------------------------------------------------------------------
# Registry access (Docker Hub, or any registry that is open or gives an
# anonymous bearer token; one that needs credentials is skipped gracefully)
# --------------------------------------------------------------------------


def _failure(reason: str, *, skipped: bool = False, network_error: bool = False) -> dict[str, Any]:
    """The tagged failure dict every registry lookup returns instead of raising.

    skipped: the registry needs credentials this validator does not hold.
    network_error: the answer could not be read (unreachable, bad status,
    incomplete reply).
    Neither: a confirmed problem (404, malformed reply), reported as ERROR.
    """
    return {"ok": False, "skipped": skipped, "network_error": network_error, "reason": reason}


def _registry_headers(token: str | None, accept: str) -> dict[str, str]:
    """Accept header plus the bearer token, when the registry issued one."""
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _run_curl(
    url: str, headers: dict[str, str] | None, extra_args: list[str]
) -> tuple[int | None, bytes]:
    """Run curl with `extra_args` and split off the trailing HTTP status.

    Returns (http_status_or_None, output_before_the_status_line). On a curl
    failure the status is None and the bytes carry the error text instead.
    """
    cmd = ["curl", "-s", "-L", "-4", "-m", str(CURL_TIMEOUT_SECS), *extra_args, "-w", "\n%{http_code}"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd += [url]
    try:
        out = subprocess.run(
            cmd, capture_output=True, timeout=CURL_TIMEOUT_SECS + 10, check=False
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, str(exc).encode()
    if out.returncode != 0:
        return None, out.stderr or out.stdout
    body = out.stdout
    idx = body.rfind(b"\n")
    if idx == -1:
        return None, body
    try:
        status = int(body[idx + 1 :])
    except ValueError:
        return None, body
    return status, body[:idx]


def _curl(url: str, headers: dict[str, str] | None = None) -> tuple[int | None, bytes]:
    """Run curl and return (http_status_or_None, body_bytes).

    http_status is None when curl itself failed (DNS, timeout, connection
    reset, TLS error, ...) rather than the server returning a bad status —
    callers use that distinction to tell "confirmed missing" apart from
    "couldn't tell".
    """
    return _run_curl(url, headers, [])


def _curl_json(url: str, headers: dict[str, str] | None = None):
    """Returns (status, parsed_json_or_None, raw_body)."""
    status, body = _curl(url, headers)
    if status is None:
        return None, None, body
    if status < 200 or status >= 300:
        return status, None, body
    try:
        return status, json.loads(body), body
    except json.JSONDecodeError:
        return status, None, body


def _curl_headers(url: str, headers: dict[str, str] | None = None) -> tuple[int | None, dict[str, str]]:
    """Run curl and return (http_status_or_None, response_headers).

    The body is discarded; only headers are read. `-L` means redirects can
    produce several header blocks, so keys are overwritten as they arrive and
    the LAST value for a name wins — that is the one belonging to the
    response actually served. Header names are lower-cased (HTTP header
    names are case-insensitive and registries disagree on casing).
    """
    status, raw = _run_curl(url, headers, ["-o", os.devnull, "-D", "-"])
    if status is None:
        return None, {}
    parsed: dict[str, str] = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        parsed[name.strip().lower()] = value.strip()
    return status, parsed


def _parse_auth_challenge(header: str) -> dict[str, str]:
    """Pull the key="value" pairs out of a `WWW-Authenticate: Bearer …` header."""
    return dict(re.findall(r'(\w+)="([^"]*)"', header))


def _registry_token(registry_host: str | None, repo: str) -> tuple[str | None, str, dict | None]:
    """Get a pull token for repo, returning (token, api_base, error_or_None).

    Docker Hub keeps its known-good hardcoded flow. Every other registry is
    resolved through the standard OCI bearer challenge: request /v2/, read
    the realm/service out of the 401's WWW-Authenticate header, and exchange
    them for an anonymous pull token. That is not Docker-Hub-specific — it is
    how the distribution spec says a client discovers auth — and it is what
    lets the one module on a self-hosted registry (dayz, on a GitLab
    container registry) be checked and pinned like every other.

    A registry that requires real credentials returns no token; the caller
    reports that as a skip, not a failure, since the validator has no
    business holding registry credentials.
    """
    if registry_host is None:
        api_base = "https://registry-1.docker.io"
        token_url = (
            f"https://auth.docker.io/token?service=registry.docker.io"
            f"&scope=repository:{repo}:pull"
        )
    else:
        api_base = f"https://{registry_host}"
        status, headers = _curl_headers(f"{api_base}/v2/")
        if status is None:
            return None, api_base, _failure(
                f"could not reach registry {registry_host!r}",
                network_error=True,
            )
        # An open registry answers /v2/ with 200 and needs no token at all.
        if status == 200:
            return "", api_base, None
        challenge = headers.get("www-authenticate", "")
        if not challenge.lower().startswith("bearer"):
            return None, api_base, _failure(
                f"registry {registry_host!r} answered /v2/ with HTTP {status} and no "
                "bearer challenge — it needs credentials this validator does not hold; "
                "skipping (not a failure)",
                skipped=True,
            )
        parts = _parse_auth_challenge(challenge)
        realm = parts.get("realm")
        if not realm:
            return None, api_base, _failure(
                f"registry {registry_host!r} sent a bearer challenge with no realm; skipping",
                skipped=True,
            )
        token_url = f"{realm}?service={parts.get('service', '')}&scope=repository:{repo}:pull"

    status, body, raw = _curl_json(token_url)
    if status is None:
        return None, api_base, _failure(
            f"could not reach the token endpoint ({raw[:200]!r})",
            network_error=True,
        )
    if status != 200 or not body:
        return None, api_base, _failure(
            f"token endpoint returned HTTP {status}",
            network_error=True,
        )
    # Docker Hub returns `token`; the OCI spec also allows `access_token`,
    # which is what GitLab's registry returns.
    token = body.get("token") or body.get("access_token")
    if not token:
        return None, api_base, _failure(
            f"registry issued no anonymous pull token for {repo!r} — it likely "
            "requires credentials; skipping (not a failure)",
            skipped=True,
        )
    return token, api_base, None


def resolve_digest(image_ref: str) -> dict[str, Any]:
    """Resolve an image reference to the digest its tag currently points at.

    Return shape mirrors fetch_image_config: {"ok": True, "digest": "sha256:…"}
    or {"ok": False, "skipped": bool, "network_error": bool, "reason": str}.

    This deliberately returns the digest of the TAG manifest — which for a
    multi-arch image is the index (manifest-list) digest, covering every
    platform the tag publishes. It must never be confused with the
    per-platform digest fetch_image_config drills down to: pinning that
    would silently reduce a module to a single architecture and break the
    arm64 half of the e2e matrix.
    """
    registry_host, repo, reference = _parse_ref(image_ref)
    token, api_base, err = _registry_token(registry_host, repo)
    if err is not None:
        return err

    headers = _registry_headers(token, MANIFEST_ACCEPT)
    status, resp_headers = _curl_headers(f"{api_base}/v2/{repo}/manifests/{reference}", headers)
    if status is None:
        return _failure(f"could not reach {api_base} resolving {image_ref!r}", network_error=True)
    if status == 404:
        return _failure(f"{image_ref}: HTTP 404 — repository or tag does not exist")
    if status != 200:
        return _failure(
            f"registry returned HTTP {status} resolving {image_ref!r}",
            network_error=True,
        )
    digest = resp_headers.get("docker-content-digest")
    if not digest:
        return _failure(
            f"{image_ref}: registry served the manifest without a "
            "Docker-Content-Digest header, so there is nothing authoritative to pin to",
            network_error=True,
        )
    # --pin writes this value verbatim into template.yaml, so a hostile or
    # broken registry must not be able to inject arbitrary text there.
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return _failure(
            f"{image_ref}: registry returned a malformed Docker-Content-Digest "
            f"{digest[:80]!r}; refusing to pin it",
        )
    return {"ok": True, "digest": digest}


def _parse_ref(image_ref: str) -> tuple[str | None, str, str]:
    """Split an image reference into (registry_host_or_None, repo, reference).

    registry_host is None for Docker Hub (bare `user/repo` or official
    `repo`, both normalized to Docker Hub's `library/` namespace). For any
    other registry it is the bare host, and `repo` has that host stripped —
    that is the form both the /v2/ URL path and the token scope take, so
    leaving it on produces 404s on every request.

    `reference` is whatever the registry accepts after /manifests/: a tag,
    or a digest when the ref is pinned. Modules pin with the readable
    `repo:tag@sha256:…` form, where the tag is decorative and the digest
    wins; the tag must be dropped here or it stays glued to the repo path.
    """
    if "@" in image_ref:
        repo_part, tag = image_ref.split("@", 1)
        # `repo:tag@sha256:…` — discard the decorative tag, keep the digest.
        if ":" in repo_part.rsplit("/", 1)[-1]:
            repo_part = repo_part.rsplit(":", 1)[0]
    elif ":" in image_ref.rsplit("/", 1)[-1]:
        repo_part, tag = image_ref.rsplit(":", 1)
    else:
        repo_part, tag = image_ref, "latest"

    first_segment = repo_part.split("/", 1)[0]
    is_custom_registry = "." in first_segment or ":" in first_segment or first_segment == "localhost"
    if is_custom_registry:
        # A host with no repository path after it is not a usable reference;
        # hand it back whole so the caller reports it rather than IndexError.
        if "/" not in repo_part:
            return first_segment, repo_part, tag
        return first_segment, repo_part.split("/", 1)[1], tag

    if "/" not in repo_part:
        repo_part = f"library/{repo_part}"
    return None, repo_part, tag


def fetch_image_config(image_ref: str) -> dict[str, Any]:
    """Resolve an image reference to its OCI config, or a tagged failure.

    Return shape: either
      {"ok": True, "config": {...}}
    or
      {"ok": False, "skipped": bool, "network_error": bool, "reason": str}
    """
    registry_host, repo, tag = _parse_ref(image_ref)
    token, api_base, err = _registry_token(registry_host, repo)
    if err is not None:
        return err
    headers = _registry_headers(token, MANIFEST_ACCEPT)

    manifest_url = f"{api_base}/v2/{repo}/manifests/{tag}"
    status, manifest, raw = _curl_json(manifest_url, headers)
    if status is None:
        return _failure(f"could not reach {api_base} ({raw[:200]!r})", network_error=True)
    if status == 404:
        return _failure(f"{image_ref}: HTTP 404 — repository or tag does not exist")
    if status != 200 or manifest is None:
        return _failure(
            f"registry returned HTTP {status} resolving the manifest",
            network_error=True,
        )

    if "manifests" in manifest:  # multi-arch index / manifest list
        chosen = None
        for m in manifest["manifests"]:
            platform = m.get("platform", {})
            if platform.get("architecture") == "amd64" and platform.get("os") == "linux":
                chosen = m
                break
        if chosen is None and manifest["manifests"]:
            chosen = manifest["manifests"][0]
        if chosen is None:
            return _failure(f"{image_ref}: manifest list has no platform entries")
        digest = chosen["digest"]
        status, manifest, raw = _curl_json(
            f"{api_base}/v2/{repo}/manifests/{digest}", headers
        )
        if status is None:
            return _failure(
                f"could not reach {api_base} resolving platform manifest ({raw[:200]!r})",
                network_error=True,
            )
        if status != 200 or manifest is None:
            return _failure(
                f"registry returned HTTP {status} resolving the platform manifest",
                network_error=True,
            )

    config_ref = manifest.get("config", {})
    config_digest = config_ref.get("digest")
    if not config_digest:
        return _failure(f"{image_ref}: manifest has no config blob reference")
    blob_headers = _registry_headers(token, "*/*")
    status, config, raw = _curl_json(
        f"{api_base}/v2/{repo}/blobs/{config_digest}", blob_headers
    )
    if status is None:
        return _failure(
            f"could not reach {api_base} fetching the config blob ({raw[:200]!r})",
            network_error=True,
        )
    if status != 200 or config is None:
        return _failure(
            f"registry returned HTTP {status} fetching the config blob",
            network_error=True,
        )

    return {"ok": True, "config": config.get("config", {}) or {}}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def get_path(d: dict, dotted: str):
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def parse_uid(user_field: str) -> int | None:
    if not user_field:
        return None
    part = user_field.split(":", 1)[0]
    try:
        return int(part)
    except ValueError:
        return None


def image_declares_nonroot(user_field: str | None) -> bool:
    if not user_field:
        return False
    part = user_field.split(":", 1)[0]
    if part == "root":
        return False
    uid = parse_uid(user_field)
    if uid == 0:
        return False
    return True


def _dir_prefix_or_equal(path: str, mount: str) -> bool:
    """True if `path` == mount, or `path` is strictly inside the `mount` dir."""
    if not path or not mount:
        return False
    p = path.rstrip("/")
    m = mount.rstrip("/")
    return p == m or p.startswith(m + "/")


def _image_env_names(cfg: dict) -> set[str]:
    """Names of the env vars the image config bakes in (`NAME=value` entries)."""
    return {e.split("=", 1)[0] for e in cfg.get("Env") or []}


def _steamcmd_shaped(cfg: dict) -> bool:
    if any("STEAM" in name.upper() for name in _image_env_names(cfg)):
        return True
    if "steamcmd" in (cfg.get("WorkingDir") or "").lower():
        return True
    for lst in (cfg.get("Entrypoint") or [], cfg.get("Cmd") or []):
        for tok in lst:
            if "steamcmd" in (tok or "").lower():
                return True
    return False


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


def rule_no_entrypoint_shell_cmd(spec: dict, cfg: dict, image_ref: str) -> list[Finding]:
    """Rule 1 (ERROR): no ENTRYPOINT + bare shell CMD needs spec.command.

    Historical bug: ARK's image has no ENTRYPOINT and CMD == ["/bin/bash"].
    With no TTY, that's a non-interactive bash that reads EOF on stdin and
    exits 0 immediately — infinite empty-log restart loop.

    Deliberately narrower than "Cmd[0] is a shell binary": `bash script.sh`
    (two-element Cmd, e.g. joedwards32/cs2's `["bash", "entry.sh"]`) is a
    completely normal, working script invocation, not this bug — only a
    *bare* shell with no script argument reproduces the EOF-exit failure,
    so this only fires when len(Cmd) == 1.
    """
    entrypoint = cfg.get("Entrypoint") or []
    cmd = cfg.get("Cmd") or []
    if entrypoint or not cmd:
        return []
    basename = (cmd[0] or "").rsplit("/", 1)[-1]
    if len(cmd) == 1 and basename in ("bash", "sh"):
        if not spec.get("command"):
            return [
                Finding(
                    ERROR,
                    "no-entrypoint-shell-cmd",
                    f"image {image_ref!r} has no ENTRYPOINT and CMD is bare {cmd!r} — "
                    "a non-interactive container reads EOF on stdin and exits 0 "
                    "instantly (restart-loops with an empty log). spec.command "
                    "MUST be set.",
                )
            ]
    return []


def rule_nonroot_requires_runasuser(spec: dict, cfg: dict, image_ref: str) -> list[Finding]:
    """Rule 2 (ERROR): image's non-root User needs a matching runAsUser.

    Historical bug: Project Zomboid's image is rootless (uid 10000);
    running it as root failed outright.
    """
    user = cfg.get("User") or ""
    if not image_declares_nonroot(user):
        return []
    run_as_user = get_path(spec, "security.runAsUser")
    if run_as_user is None:
        return [
            Finding(
                ERROR,
                "nonroot-user-needs-runasuser",
                f"image {image_ref!r} declares non-root User={user!r} but "
                "spec.security.runAsUser is unset — the container's data "
                "volume needs spec.security.fsGroup too, or the non-root "
                "process can't write to a freshly provisioned PVC.",
            )
        ]
    img_uid = parse_uid(user)
    if img_uid is not None and int(run_as_user) != img_uid:
        return [
            Finding(
                ERROR,
                "runasuser-mismatch",
                f"image {image_ref!r} User={user!r} resolves to uid {img_uid}, "
                f"but spec.security.runAsUser={run_as_user} — these must match "
                "numerically (a wrong-but-nonzero uid fails exactly like the "
                "Project Zomboid uid-1000-vs-10000 bug).",
            )
        ]
    # img_uid is None for a bare name (e.g. "steam"): the real numeric uid
    # cannot be resolved without reading /etc/passwd out of the image's
    # filesystem layers, which this validator deliberately does not do (too
    # expensive for a preflight check). Presence of *some* runAsUser is
    # verified above; the exact value can't be cross-checked statically here.
    return []


def rule_runasuser_requires_home(spec: dict, cfg: dict, image_ref: str) -> list[Finding]:
    """Rule 3: runAsUser without a HOME (image or template) is risky.

    Historical bug: Project Zomboid set runAsUser but that silently drops
    the $HOME the image's own USER directive would have provided; SteamCMD
    resolved "$HOME/Steam" to "//Steam" and died.

    Severity is calibrated: ERROR only when the image looks SteamCMD-shaped
    (see _steamcmd_shaped and the module docstring for why — ARK sets
    runAsUser with no baked/declared HOME and is provably fine, since its
    start_server script never reads $HOME).
    """
    run_as_user = get_path(spec, "security.runAsUser")
    if run_as_user is None:
        return []
    if "HOME" in _image_env_names(cfg):
        return []
    tmpl_env = spec.get("env") or []
    if any(e.get("name") == "HOME" for e in tmpl_env):
        return []
    steamish = _steamcmd_shaped(cfg)
    level = ERROR if steamish else WARN
    detail = (
        "image looks SteamCMD-shaped (env/paths mention 'steam') — this is "
        "the exact Project Zomboid $HOME/Steam pattern"
        if steamish
        else "no SteamCMD signal detected in this image's static config, so "
        "this is advisory rather than a confirmed repro — a static config "
        "check can't see whether the entrypoint script even reads $HOME"
    )
    return [
        Finding(
            level,
            "runasuser-missing-home",
            f"image {image_ref!r}: spec.security.runAsUser is set, the image "
            f"declares no HOME env, and the template doesn't set one either "
            f"({detail}).",
        )
    ]


def rule_mount_shadowing(spec: dict, cfg: dict, image_ref: str) -> list[Finding]:
    """Rule 4: storage.mountPath must not shadow baked-in image content.

    Historical bug: Garry's Mod / Project Zomboid / 7 Days to Die all
    mounted an empty PVC directly over the directory holding the image's
    own entrypoint script (or its whole game install), so the container
    couldn't exec at all. Project Zomboid's actual original mountPath was
    `/home/steam` — exactly the parent of that image's `entrypoint.sh` —
    confirmed in this repo's git history (commit 64fbf82).

    ERROR: mountPath equals, or is an ancestor directory of, the resolved
    Entrypoint/Cmd executable's absolute path — this is the literal repro
    of the historical bug.

    WARN only: mountPath equals the image's bare WorkingDir. This is
    deliberately not an ERROR — see the module docstring: ARK and
    minecraft-java both have mountPath == WorkingDir == a Volume the image
    declares for exactly this purpose, and are fine. WorkingDir alone
    doesn't tell us whether the image bakes files there; the
    Entrypoint/Cmd-prefix check above is the actual strong signal.

    WARN also: mountPath is a strict ancestor of a declared image Volume
    (not equal to it) — potentially intentional (v-rising covers two
    volumes with one parent-mounted PVC, documented in its template), but
    worth a human glance in case something else under that root is baked.
    """
    mount = get_path(spec, "storage.mountPath")
    if not mount:
        return []
    findings: list[Finding] = []
    entrypoint = cfg.get("Entrypoint") or []
    cmd = cfg.get("Cmd") or []
    exe = entrypoint[0] if entrypoint else (cmd[0] if cmd else None)
    if exe and exe.startswith("/") and _dir_prefix_or_equal(exe, mount):
        which = "Entrypoint" if entrypoint else "Cmd"
        findings.append(
            Finding(
                ERROR,
                "mount-shadows-launcher",
                f"image {image_ref!r}: storage.mountPath={mount!r} would shadow "
                f"the launcher ({which}[0]={exe!r}) — an empty PVC there means "
                "the container can't even exec.",
            )
        )
        return findings  # strongest signal found; skip the weaker checks below

    working_dir = cfg.get("WorkingDir")
    if working_dir and working_dir.rstrip("/") == mount.rstrip("/"):
        findings.append(
            Finding(
                WARN,
                "mount-equals-workingdir",
                f"image {image_ref!r}: storage.mountPath equals the image's "
                f"WorkingDir ({working_dir!r}). Not necessarily a bug (verify "
                "case-by-case whether the image bakes files there at build "
                "time) — confirm before assuming it's safe.",
            )
        )

    for vol in cfg.get("Volumes") or {}:
        if vol.rstrip("/") != mount.rstrip("/") and _dir_prefix_or_equal(vol, mount):
            findings.append(
                Finding(
                    WARN,
                    "mount-is-volume-ancestor",
                    f"image {image_ref!r}: storage.mountPath={mount!r} is an "
                    f"ancestor of declared image volume {vol!r}. Fine if "
                    "covering multiple volumes with one PVC is intentional "
                    "(document it), but confirm nothing else under that root "
                    "is baked content.",
                )
            )
    return findings


def rule_image_exists(image_ref: str, result: dict) -> list[Finding]:
    """Rule 5: the declared image must actually resolve on the registry."""
    if result.get("ok"):
        return []
    if result.get("skipped"):
        return [Finding(WARN, "image-check-skipped", f"{image_ref!r}: {result['reason']}")]
    if result.get("network_error"):
        return [
            Finding(
                WARN,
                "image-check-network-error",
                f"{image_ref!r}: could not verify the image exists ({result['reason']}) "
                "— treated as non-blocking so a registry blip never fails the build.",
            )
        ]
    return [Finding(ERROR, "image-not-found", result["reason"])]


def rule_images_pinned(spec: dict) -> list[Finding]:
    """Rule 10: whatever a user gets WITHOUT choosing must be pinned by digest.

    A floating tag means a pod restart can swap the game binary under a live
    world with no version bump and no changelog. This is not hypothetical:
    `passivelemon/terraria-docker:terraria-latest` moved from Terraria 1.4.4.9
    to 1.4.5.6, changed the network protocol, and broke the e2e Terraria bot.

    The line this rule draws is between defaults and choices:

    - ERROR on an unpinned `spec.image`, and on an unpinned version entry
      marked `default: true`. Between them these are what a server runs when
      the user expressed no preference, so they must be immutable.
    - WARN on any other unpinned version entry. A module may legitimately
      offer a moving channel (factorio's "Experimental", valheim's "Public
      Test") — selecting one is the user's explicit, labelled choice, which
      is exactly the escape hatch the roadmap asked for. The WARN keeps them
      visible in CI output without blocking them.

    This check is pure string inspection with no registry call, so a network
    blip can never downgrade it to "couldn't verify" the way the
    image-exists rules degrade.
    """
    findings: list[Finding] = []

    def pinned(ref: str) -> bool:
        return "@sha256:" in ref

    image = spec.get("image")
    if image and not pinned(image):
        findings.append(
            Finding(
                ERROR,
                "unpinned-default-image",
                f"spec.image={image!r} floats. A server that selects no version runs "
                "this image, so an upstream retag silently changes the game binary. "
                "Pin it as repo:tag@sha256:… (run `python3 validate.py --pin`); keep a "
                "moving tag only in a labelled spec.versions entry.",
            )
        )

    for v in spec.get("versions") or []:
        ref = v.get("image")
        if not ref or pinned(ref):
            continue
        vid = v.get("id", "<no id>")
        if v.get("default"):
            findings.append(
                Finding(
                    ERROR,
                    "unpinned-default-version",
                    f"spec.versions[{vid}] is marked default: true but its image "
                    f"{ref!r} floats — this is what a new server gets without the user "
                    "choosing. Pin it (`python3 validate.py --pin`).",
                )
            )
        else:
            findings.append(
                Finding(
                    WARN,
                    "unpinned-version-image",
                    f"spec.versions[{vid}] image {ref!r} floats. That is allowed for a "
                    "deliberately-moving channel the user picks by name; if this entry "
                    "is meant to identify a specific build, pin it.",
                )
            )

    return findings


def rule_rcon_protocol(spec: dict) -> list[Finding]:
    """Rule 6: rcon.protocol must be one the agent actually implements."""
    rcon = spec.get("rcon")
    if not rcon:
        return []
    proto = rcon.get("protocol")
    if proto is None:
        # The CRD marks Protocol +kubebuilder:default=source, so an omitted
        # key resolves to "source" at apply time — not a missing/invalid value.
        return []
    if proto not in RCON_PROTOCOLS:
        return [
            Finding(
                ERROR,
                "bad-rcon-protocol",
                f"rcon.protocol={proto!r} is not one of "
                f"{'/'.join(sorted(RCON_PROTOCOLS))} — the agent implements no others.",
            )
        ]
    return []


# Security settings a template can mark risky (spec.security.risky). Keep in
# sync with SecurityRiskSpec in operator/api/v1alpha1/gametemplate_types.go.
RISKY_SECURITY_KEYS = ("runAsUser", "runAsGroup", "fsGroup", "volumeOwnershipCheck")
RISKY_REASON_MAX_LEN = 200


def rule_risky_key_known(spec: dict) -> list[Finding]:
    """spec.security.risky may only name the four overridable settings."""
    risky = get_path(spec, "security.risky")
    if not isinstance(risky, dict):
        return []
    findings: list[Finding] = []
    for key in risky:
        if key not in RISKY_SECURITY_KEYS:
            findings.append(
                Finding(
                    ERROR,
                    "risky-unknown-key",
                    f"spec.security.risky.{key} is not one of "
                    f"{'/'.join(RISKY_SECURITY_KEYS)} — only those settings can be marked risky.",
                )
            )
    return findings


def rule_risky_reason_length(spec: dict) -> list[Finding]:
    """Each spec.security.risky.<key>.reason is at most 200 characters."""
    risky = get_path(spec, "security.risky")
    if not isinstance(risky, dict):
        return []
    findings: list[Finding] = []
    for key, note in risky.items():
        if not isinstance(note, dict):
            continue
        reason = note.get("reason")
        if isinstance(reason, str) and len(reason) > RISKY_REASON_MAX_LEN:
            findings.append(
                Finding(
                    ERROR,
                    "risky-reason-too-long",
                    f"spec.security.risky.{key}.reason is {len(reason)} characters; "
                    f"the limit is {RISKY_REASON_MAX_LEN}.",
                )
            )
    return findings


def rule_ownership_check_needs_fsgroup(spec: dict) -> list[Finding]:
    """volumeOwnershipCheck without fsGroup has no effect (warn only)."""
    if get_path(spec, "security.volumeOwnershipCheck") is None:
        return []
    if get_path(spec, "security.fsGroup") is not None:
        return []
    return [
        Finding(
            WARN,
            "ownership-check-without-fsgroup",
            "spec.security.volumeOwnershipCheck is set but spec.security.fsGroup is not; "
            "the ownership check has no effect without a filesystem group.",
        )
    ]


def rule_mods_loaders_requires_versions(spec: dict) -> list[Finding]:
    """Rule 7: capabilities.mods.loaders needs a non-empty spec.versions."""
    mods = get_path(spec, "capabilities.mods")
    if not mods:
        return []
    loaders = mods.get("loaders")
    if loaders:
        versions = spec.get("versions") or []
        if not versions:
            return [
                Finding(
                    ERROR,
                    "mods-loaders-without-versions",
                    "capabilities.mods.loaders is set but spec.versions is "
                    "empty — no version entry ever selects a loader key, so "
                    "mods silently disable.",
                )
            ]
    return []


def rule_puid_image_needs_fsgroup(spec: dict, cfg: dict, image_ref: str) -> list[Finding]:
    """Rule 8: images with PUID/PGID privilege drop need fsGroup.

    Historical bug: thijsvanloef/palworld-server-docker has User: "" (starts as root)
    but Env declares PUID=1000/PGID=1000, dropping privileges at runtime. Without
    spec.security.fsGroup, the data PVC is root-owned and the dropped-privilege
    user can't write — leading to "PalServer.sh is not executable" and restart loops.

    ERROR: image declares PUID/PGID in Env but template has no fsGroup.
    WARN: template sets runAsUser on a PUID-style image (image needs to start as
    root in order to drop privileges).
    """
    if not _image_env_names(cfg) & {"PUID", "PGID"}:
        return []

    findings: list[Finding] = []

    fs_group = get_path(spec, "security.fsGroup")
    if fs_group is None:
        findings.append(
            Finding(
                # WARN, not ERROR. A PUID/PGID image is a *risk* signal, not proof of
                # breakage: many such images chown the volume themselves while still
                # root, before dropping. factorio, rust and terraria all do this and
                # run fine with no fsGroup. But palworld does NOT — once dropped it
                # could not chmod +x the files SteamCMD had just installed
                # ("./PalServer.sh is not executable."), exited 0, and restart-looped
                # 92 times. So: flag it for a human, don't fail the build.
                WARN,
                "puid-image-needs-fsgroup",
                f"image {image_ref!r} declares PUID/PGID in Env (its entrypoint drops "
                "privileges at runtime) but spec.security.fsGroup is unset. If the image "
                "does not chown the data volume before dropping, the dropped user cannot "
                "write its own install — palworld hit exactly this ('./PalServer.sh is not "
                "executable.', exit 0, 92 restarts). Verify, and set spec.security.fsGroup "
                "to the PUID if needed. Do NOT set runAsUser: the image must start as root "
                "in order to drop.",
            )
        )

    run_as_user = get_path(spec, "security.runAsUser")
    if run_as_user is not None:
        findings.append(
            Finding(
                WARN,
                "puid-image-with-runasuser",
                f"image {image_ref!r} declares PUID/PGID (needs to start as root "
                "to drop privileges), but spec.security.runAsUser={run_as_user} — "
                "this forces the container to start as non-root, preventing the "
                "privilege-drop mechanism from working. Remove spec.security.runAsUser "
                "and rely on fsGroup for permissions.",
            )
        )

    return findings


def rule_credential_fields_must_be_password(spec: dict) -> list[Finding]:
    """Rule 9: credential-shaped config fields must have type: password.

    Config fields whose names look like credentials (PASSWORD, TOKEN, SECRET,
    etc.) are stored in plaintext in the GameServer CR and etcd if type is not
    'password'. Only 'type: password' stores values in a per-GameServer Secret
    and injects them via SecretKeyRef — the value never lands inline in the CR,
    pod spec, or etcd.

    Historical bug (caught in cs2): SRCDS_TOKEN (a Steam Game Server Login Token)
    was declared as 'type: string', so it would have been stored in plaintext in
    the CR and visible to anyone with kubectl read access.

    ERROR: name looks credential-shaped but type is not 'password'.
    Skip: type is 'bool' or 'int' (a boolean flag named 'PASSWORD_ENABLED' is not
    a credential even if the name matches).
    """
    config_schema = spec.get("configSchema") or []
    findings: list[Finding] = []

    # Credential name patterns to match (case-insensitive)
    credential_substrings = {
        "PASSWORD",
        "PASSWD",
        "PASS",
        "TOKEN",
        "SECRET",
        "APIKEY",
        "API_KEY",
        "AUTHKEY",
        "GSLT",
        "CREDENTIAL",
    }

    for entry in config_schema:
        if not isinstance(entry, dict):
            continue

        name = entry.get("name", "")
        field_type = entry.get("type", "")

        # Skip non-credential types (bool/int are never credentials)
        if field_type in ("bool", "int"):
            continue

        # Check if name contains any credential substring (case-insensitive)
        name_upper = name.upper()
        if any(substring in name_upper for substring in credential_substrings):
            if field_type != "password":
                findings.append(
                    Finding(
                        ERROR,
                        "credential-field-must-be-password",
                        f"config field {name!r} looks credential-shaped but "
                        f"type={field_type!r} (not 'password') — the value will be "
                        "stored in plaintext in the GameServer CR, etcd, and visible "
                        "in 'kubectl get gameserver -o yaml'. Set type: password so "
                        "the operator stores this in a per-GameServer Secret instead.",
                    )
                )

    return findings


def rule_template_version_matches_module(spec: dict, module_version: str | None, template_path: Path) -> list[Finding]:
    """Rule 11: GameTemplate spec.version must match module.yaml version.

    Historical bug: minecraft-java template.yaml had spec.version 2.8.1 while
    module.yaml was 2.9.0, causing the wizard to display an outdated version.
    The template must stay in lockstep with the module's declared version.
    """
    if module_version is None:
        return []

    spec_version = spec.get("version", "")
    if spec_version == module_version:
        return []

    return [
        Finding(
            ERROR,
            "template-version-drift",
            f"{template_path.name}: spec.version={spec_version!r} but module.yaml version={module_version!r} — "
            "these must match exactly (template versions say 'lockstep'). Update template spec.version to "
            f"{module_version!r}.",
        )
    ]


CHANGELOG = "changelog.yaml"

LAYOUT_ENFORCED_MODULES = {
    "cs2",
    "palworld",
    "fivem",
    "rust",
    "project-zomboid",
    "team-fortress-2",
    "dayz",
    "farming-simulator-25",
    "euro-truck-simulator-2",
    "garrys-mod",
    "mount-and-blade-2-bannerlord",
    "terraria",
    "7-days-to-die",
    "tmodloader",
    "beammp",
    "ark-survival-ascended",
    "left-4-dead-2",
    "factorio",
    "the-isle",
    "dont-starve-together",
    "valheim",
    "satisfactory",
    "ark-survival-evolved",
    "arma-reforger",
    "squad",
    "enshrouded",
    "minecraft-java",
    "minecraft-proxy",
    "nuclear-option",
    "v-rising",
    "minecraft-bedrock",
    "conan-exiles",
    "unturned",
    "core-keeper",
    "vintage-story",
}


def rule_directory_layout(module_dir: Path) -> list[Finding]:
    """Ensure required metadata, documentation, and samples are present.

    Fires at ERROR severity when README.md, specs.md, or a non-empty samples/
    directory is missing. Scoped to every official module listed in
    LAYOUT_ENFORCED_MODULES (add a new module there) or any module with a
    .layout-enforced marker file.
    """
    if module_dir.name not in LAYOUT_ENFORCED_MODULES and not (module_dir / ".layout-enforced").exists():
        return []

    findings: list[Finding] = []
    readme = module_dir / "README.md"
    if not readme.is_file() or readme.stat().st_size == 0:
        findings.append(Finding(ERROR, "missing-layout-file", "module is missing README.md"))

    specs = module_dir / "specs.md"
    if not specs.is_file() or specs.stat().st_size == 0:
        findings.append(Finding(ERROR, "missing-layout-file", "module is missing specs.md"))

    samples = module_dir / "samples"
    if not samples.is_dir() or not any(samples.iterdir()):
        findings.append(Finding(ERROR, "missing-layout-file", "module is missing non-empty samples/ directory"))

    return findings


def rule_release_note(module_dir: Path) -> list[Finding]:
    """The version in module.yaml must have an entry in changelog.yaml.

    The panel shows these notes before a module is updated, so a version
    published without one hides what changed. Scoped like the directory
    layout rule. The format itself is checked by `gp-module validate`.
    """
    if module_dir.name not in LAYOUT_ENFORCED_MODULES and not (module_dir / ".layout-enforced").exists():
        return []
    try:
        module = yaml.safe_load((module_dir / "module.yaml").read_text(encoding="utf-8"))
        version = str(module["version"])
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        return []  # reported by the module.yaml rules

    def missing(why: str) -> list[Finding]:
        return [
            Finding(
                ERROR,
                "release-note-missing",
                f"{module_dir.name} {version} has no release note: {why}. "
                f"Add an entry for {version} at the top of `releases` in changelog.yaml.",
            )
        ]

    path = module_dir / CHANGELOG
    if not path.is_file():
        return missing("changelog.yaml does not exist")
    try:
        releases = yaml.safe_load(path.read_text(encoding="utf-8"))["releases"]
        noted = {str(entry["version"]) for entry in releases if str(entry.get("notes") or "").strip()}
    except (yaml.YAMLError, KeyError, TypeError, AttributeError) as exc:
        return missing(f"changelog.yaml cannot be read ({exc})")
    return [] if version in noted else missing("changelog.yaml does not name this version")


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def collect_image_refs(spec: dict) -> list[str]:
    """spec.image then every spec.versions[].image, deduplicated in order."""
    refs = [spec.get("image")] + [v.get("image") for v in spec.get("versions") or []]
    return list(dict.fromkeys(r for r in refs if r))


def validate_module(spec: dict, cache: dict[str, dict], module_dir: Path | None = None) -> list[Finding]:
    findings: list[Finding] = []
    image_refs = collect_image_refs(spec)
    if not image_refs:
        return [Finding(ERROR, "no-image", "spec.image is not set")]

    for ref in image_refs:
        if ref not in cache:
            cache[ref] = fetch_image_config(ref)
        findings += rule_image_exists(ref, cache[ref])

    for ref in image_refs:
        result = cache[ref]
        if not result.get("ok"):
            continue
        cfg = result["config"]
        findings += rule_no_entrypoint_shell_cmd(spec, cfg, ref)
        findings += rule_nonroot_requires_runasuser(spec, cfg, ref)
        findings += rule_runasuser_requires_home(spec, cfg, ref)
        findings += rule_mount_shadowing(spec, cfg, ref)
        findings += rule_puid_image_needs_fsgroup(spec, cfg, ref)

    findings += rule_rcon_protocol(spec)
    findings += rule_risky_key_known(spec)
    findings += rule_risky_reason_length(spec)
    findings += rule_ownership_check_needs_fsgroup(spec)
    findings += rule_mods_loaders_requires_versions(spec)
    findings += rule_credential_fields_must_be_password(spec)
    findings += rule_images_pinned(spec)

    # Check template version matches module.yaml if we have the module dir
    if module_dir:
        module_yaml_path = module_dir / "module.yaml"
        if module_yaml_path.exists():
            try:
                module_doc = yaml.safe_load(module_yaml_path.read_text())
            except yaml.YAMLError as exc:
                findings.append(
                    Finding(ERROR, "module-yaml-unparseable", f"could not parse module.yaml: {exc}")
                )
            else:
                if isinstance(module_doc, dict):
                    template_path = module_dir / "template.yaml"
                    findings += rule_template_version_matches_module(spec, module_doc.get("version"), template_path)
                else:
                    findings.append(
                        Finding(ERROR, "module-yaml-invalid", "module.yaml is not a mapping")
                    )

    return findings


# --------------------------------------------------------------------------
# Pin mode (`--pin`): rewrite every declared image to repo:tag@sha256:…
# --------------------------------------------------------------------------

# Matches a YAML `image:` value at any indent, with or without a leading
# sequence dash, capturing any trailing comment so it survives the rewrite.
_IMAGE_LINE_RE = re.compile(r"^(\s*(?:-\s+)?image:\s*)(\S+)(\s*(?:#.*)?)$")

# The same for a one-line flow mapping, the form customVersion.images uses:
# `- { below: "1.17", image: repo:tag@sha256:… }`. One image per line.
_FLOW_IMAGE_LINE_RE = re.compile(
    r"^(\s*-\s+\{(?:[^#]*,)?\s*image:\s*)([^\s,{}]+)(\s*[,}].*)$"
)

# Opt-out marker: an image line carrying this trailing comment is left
# floating by pin mode. It exists because a module may deliberately offer a
# moving channel the user picks by name -- factorio's "Experimental",
# terraria's tmodloader pre-release -- and freezing those would defeat the
# entry's whole purpose. A comment rather than a schema field keeps this
# codegen-free: no CRD change, no regenerated manifests, and rule_images_pinned
# already tolerates an unpinned non-default version entry.
FLOATING_MARKER = "# gameplane:floating"


def _unpinned(image_ref: str) -> str:
    """Strip any digest, leaving repo:tag — what a refresh must re-resolve.

    Resolving an already-pinned ref just returns the digest it already
    carries, so re-pinning has to go back to the tag to pick up new upstream
    builds. A ref pinned without a tag can only be refreshed as :latest,
    which is why pin mode always writes the readable repo:tag@digest form.
    """
    if "@" not in image_ref:
        return image_ref
    repo_part = image_ref.split("@", 1)[0]
    return repo_part if ":" in repo_part.rsplit("/", 1)[-1] else f"{repo_part}:latest"


# A plain MAJOR.MINOR.PATCH version line, optionally quoted, optionally
# followed by a comment. module.yaml's is the top-level key; template.yaml's
# is the key indented by exactly two spaces inside the `spec:` block, so a
# deeper `version:` (a schema property, a spec.versions entry) never matches.
_VERSION_VALUE = r"""(["']?)([0-9]+\.[0-9]+\.[0-9]+)\2([ \t]*|[ \t]+#.*)$"""
_MODULE_VERSION_LINE_RE = re.compile(r"^(version:[ \t]+)" + _VERSION_VALUE)
_SPEC_VERSION_LINE_RE = re.compile(r"^(  version:[ \t]+)" + _VERSION_VALUE)
_SPEC_KEY_RE = re.compile(r"^spec:[ \t]*(?:#.*)?$")


def bump_patch_version(text: str, *, in_spec: bool) -> tuple[str, str, str] | None:
    """Add one to the patch number of the version line in a YAML file's text.

    in_spec selects template.yaml's spec.version; otherwise the top-level
    version of module.yaml. Returns (new_text, old_version, new_version), or
    None when there is no such line holding a plain X.Y.Z version. Only that
    line changes, so comments, quoting and line endings survive.
    """
    pattern = _SPEC_VERSION_LINE_RE if in_spec else _MODULE_VERSION_LINE_RE
    lines = text.splitlines(keepends=True)
    inside_spec = False
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if in_spec and body and not body.startswith((" ", "\t", "#")):
            # Any other top-level line starts or ends the spec block.
            inside_spec = _SPEC_KEY_RE.match(body) is not None
            continue
        if in_spec and not inside_spec:
            continue
        m = pattern.match(body)
        if not m:
            continue
        prefix, quote, old, suffix = m.groups()
        major, minor, patch = old.split(".")
        new = f"{major}.{minor}.{int(patch) + 1}"
        lines[index] = f"{prefix}{quote}{new}{quote}{suffix}{line[len(body):]}"
        return "".join(lines), old, new
    return None


def bump_module_version(module_dir: Path, template_text: str) -> tuple[str, str, str, str]:
    """Bump the patch version a module declares in both of its files.

    Returns (module_yaml_text, template_yaml_text, old_version, new_version)
    without writing anything. Raises ValueError unless module.yaml and
    spec.version carry the same plain X.Y.Z version: guessing which of the two
    is right would publish a module whose versions disagree.
    """
    module_path = module_dir / "module.yaml"
    if not module_path.is_file():
        raise ValueError("module.yaml is missing, so the module version cannot be bumped")
    module_bump = bump_patch_version(module_path.read_bytes().decode("utf-8"), in_spec=False)
    if module_bump is None:
        raise ValueError("module.yaml has no plain X.Y.Z `version:` line to bump")
    template_bump = bump_patch_version(template_text, in_spec=True)
    if template_bump is None:
        raise ValueError("template.yaml has no plain X.Y.Z `spec.version` line to bump")
    module_text, module_old, new = module_bump
    new_template_text, template_old, _ = template_bump
    if module_old != template_old:
        raise ValueError(
            f"module.yaml version {module_old} and template.yaml spec.version "
            f"{template_old} differ; make them match before pinning"
        )
    return module_text, new_template_text, module_old, new


def add_refresh_note(text: str, version: str, images: list[str], date: str) -> str:
    """Put an ordinary note about refreshed images at the top of a changelog.

    Line-based like the rest of --pin, so the notes people wrote stay as they
    are. Raises ValueError when there is no `releases:` line to add it under.
    """
    m = re.search(r"^releases:[ \t]*(?:#[^\r\n]*)?(\r?\n)", text, re.MULTILINE)
    if m is None:
        raise ValueError(f"{CHANGELOG} has no `releases:` line to add the release note under")
    lines = [
        f"  - version: {version}",
        f"    date: {date}",
        "    notes: |",
        f"      Refreshed the game server image{'s' if len(images) > 1 else ''}:",
        "",
        *(f"      - `{image}`" for image in images),
    ]
    entry = "".join(line + m.group(1) for line in lines)
    return text[: m.end()] + entry + text[m.end() :]


def pin_templates(module_dirs: list[Path]) -> int:
    """Rewrite each template.yaml's image refs to pinned digests, in place.

    A module whose pin moved also gets its patch version bumped in module.yaml
    and spec.version, because installs only pick up a changed template when the
    version changes. When that bump is not possible nothing is written for the
    module, so a module is never left with new digests under an old version.
    Its changelog.yaml gets an ordinary note that names the refreshed images.

    Deliberately line-based rather than a YAML round-trip: these templates
    carry substantial explanatory comments and deliberate formatting, and
    yaml.safe_load + yaml.dump would silently discard all of it.
    """
    digest_cache: dict[str, dict] = {}
    bumped_modules = 0
    failures: list[str] = []

    for module_dir in module_dirs:
        template_path = module_dir / "template.yaml"
        if not template_path.exists():
            continue

        # Bytes, not read_text(): text mode would rewrite CRLF line endings.
        lines = template_path.read_bytes().decode("utf-8").splitlines(keepends=True)
        out: list[str] = []
        edits: list[str] = []
        moved: list[str] = []

        for line in lines:
            body = line.rstrip("\n")
            m = _IMAGE_LINE_RE.match(body) or _FLOW_IMAGE_LINE_RE.match(body)
            if not m:
                out.append(line)
                continue
            prefix, ref, suffix = m.groups()
            if FLOATING_MARKER in suffix:
                out.append(line)
                continue
            target = _unpinned(ref.strip("\"'"))

            if target not in digest_cache:
                digest_cache[target] = resolve_digest(target)
            result = digest_cache[target]

            if not result.get("ok"):
                failures.append(f"{module_dir.name}: {target} — {result['reason']}")
                out.append(line)
                continue

            newref = f"{target}@{result['digest']}"
            if newref == ref.strip("\"'"):
                out.append(line)
                continue
            newline = f"{prefix}{newref}{suffix}"
            out.append(newline + ("\n" if line.endswith("\n") else ""))
            edits.append(f"    {ref}\n      -> {newref}")
            moved.append(target)

        if edits:
            try:
                module_text, template_text, old, new = bump_module_version(module_dir, "".join(out))
                changelog_path = module_dir / CHANGELOG
                changelog_text = None
                if changelog_path.is_file():
                    changelog_text = add_refresh_note(
                        changelog_path.read_bytes().decode("utf-8"),
                        new,
                        list(dict.fromkeys(moved)),
                        datetime.now(timezone.utc).date().isoformat(),
                    )
            except ValueError as exc:
                failures.append(f"{module_dir.name}: {exc}")
                print(f"== {module_dir.name} == NOT pinned: {exc}")
                continue
            # module.yaml first: if the second write fails, a rerun reports the mismatch.
            (module_dir / "module.yaml").write_bytes(module_text.encode("utf-8"))
            template_path.write_bytes(template_text.encode("utf-8"))
            if changelog_text is not None:
                changelog_path.write_bytes(changelog_text.encode("utf-8"))
            bumped_modules += 1
            print(f"== {module_dir.name} == ({len(edits)} ref(s) pinned)")
            for e in edits:
                print(e)
            print(f"    version {old} -> {new}")
        else:
            print(f"== {module_dir.name} == already pinned / no change")

    print("\n---")
    print(
        f"PIN SUMMARY: {bumped_modules} module version(s) bumped, "
        "each with its template rewritten."
    )
    if failures:
        # A ref that could not be resolved, or a module whose version could not
        # be bumped, is left exactly as it was, so a partial run never writes an
        # invented digest or a new digest under an old version.
        print(f"{len(failures)} problem(s); the refs concerned were left untouched:")
        for f in failures:
            print(f"  {f}")
        return 1
    return 0


def discover_modules(root: Path, names: list[str] | None) -> list[Path]:
    if names:
        return [Path(n).resolve() if Path(n).is_dir() else root / n for n in names]
    out = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and (child / "template.yaml").exists():
            out.append(child)
    return out


def find_gp_module_bin(root: Path) -> str | None:
    gp_bin = shutil.which("gp-module")
    if gp_bin:
        return gp_bin
    candidates = [
        root.parent / "bin" / "gp-module",
        root / "bin" / "gp-module",
        root.parent / "gp-module" / "bin" / "gp-module",
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def run_offline_validate(
    gp_bin: str, module_dirs: list[Path]
) -> tuple[dict[str | None, list[Finding]], str | None]:
    """Run `gp-module validate --json` and map its findings per module.

    gp-module exits non-zero whenever a module has an ERROR finding, so the
    exit code alone means nothing; what matters is whether it produced its
    JSON report. No report (it crashed, or printed something else) is returned
    as an error string, so the run fails instead of silently losing every
    offline check.
    """
    try:
        res = subprocess.run(
            [gp_bin, "validate", "--json"] + [str(d) for d in module_dirs],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return {}, f"could not run {gp_bin}: {exc}"
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        tail = (res.stderr or res.stdout).strip()[-500:] or "(no output)"
        return {}, f"gp-module validate (exit {res.returncode}) produced no JSON report: {tail}"
    if not isinstance(data, dict):
        return {}, "gp-module validate produced an unexpected JSON report"
    offline_findings: dict[str | None, list[Finding]] = {}
    for mod in data.get("modules") or []:
        # setdefault: two report entries under one name (or under none) must
        # not overwrite each other's findings.
        offline_findings.setdefault(mod.get("name"), []).extend(
            Finding(
                level=item.get("level", ERROR),
                rule=item.get("ruleId", "offline-rule"),
                message=f"{item.get('file')}:{item.get('line', 0)}: {item.get('message')}",
            )
            for item in mod.get("findings") or []
        )
    return offline_findings, None


def unmatched_offline_findings(
    offline_findings: dict[str | None, list[Finding]], scanned: set[str]
) -> dict[str | None, list[Finding]]:
    """gp-module findings reported under a name that no scanned module has.

    The per-module report only prints findings whose name is a scanned module
    folder, so anything else would vanish and leave the run green. Names with
    no findings have nothing to lose and are ignored.
    """
    return {
        name: findings
        for name, findings in offline_findings.items()
        if findings and name not in scanned
    }


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent
    args = argv[1:]

    if "-h" in args or "--help" in args:
        print("""Usage: validate.py [options] [module_names...]

Gameplane module validator.

Options:
  --offline   Run offline static preflight validation via gp-module
  --pin       Resolve and pin image digests in template.yaml, and bump the
              patch version of each module whose pin moved, with a release
              note that names the refreshed images
  -h, --help  Show this help message
""")
        return 0

    # `--pin` is a maintenance/codegen mode, not a check: it rewrites the
    # templates rather than reporting on them. Kept as a flag on this script
    # (rather than a separate tool) so it shares one registry-access
    # implementation with the rules that enforce its output.
    pin_mode = "--pin" in args
    offline_mode = "--offline" in args
    names = [a for a in args if not a.startswith("-")] or None
    module_dirs = discover_modules(root, names)

    if pin_mode:
        return pin_templates(module_dirs)

    gp_bin = find_gp_module_bin(root)

    if offline_mode:
        if not gp_bin:
            sys.stderr.write("error: gp-module binary not found; required for --offline validation\n")
            return 2
        return subprocess.run([gp_bin, "validate"] + [str(d) for d in module_dirs]).returncode

    offline_findings: dict[str | None, list[Finding]] = {}
    offline_error: str | None = None
    if gp_bin and module_dirs:
        offline_findings, offline_error = run_offline_validate(gp_bin, module_dirs)
    elif not gp_bin:
        print("NOTE: gp-module not found; the offline `gp-module validate` checks were skipped.\n")

    cache: dict[str, dict] = {}
    any_error = False
    any_module = False
    scanned: set[str] = set()

    clean, warn_only, errored = [], [], []

    for module_dir in module_dirs:
        template_path = module_dir / "template.yaml"
        if not template_path.exists():
            print(f"== {module_dir.name} ==\n  SKIP: no template.yaml\n")
            continue
        any_module = True
        scanned.add(module_dir.name)
        try:
            doc = yaml.safe_load(template_path.read_text())
        except yaml.YAMLError as exc:
            print(f"== {module_dir.name} ==\n  ERROR: could not parse template.yaml: {exc}\n")
            any_error = True
            errored.append(module_dir.name)
            continue
        spec = (doc or {}).get("spec") or {}

        findings = rule_directory_layout(module_dir) + rule_release_note(module_dir)
        findings += validate_module(spec, cache, module_dir)
        if module_dir.name in offline_findings:
            findings.extend(offline_findings[module_dir.name])
        print(f"== {module_dir.name} ==")
        if not findings:
            print("  OK (no findings)")
            clean.append(module_dir.name)
        else:
            for f in sorted(findings, key=lambda f: (f.level != ERROR, f.rule)):
                print(f"  {f}")
            if any(f.level == ERROR for f in findings):
                any_error = True
                errored.append(module_dir.name)
            else:
                warn_only.append(module_dir.name)
        print()

    if offline_error:
        print(f"ERROR [gp-module] {offline_error}\n")
        any_error = True

    for name, findings in unmatched_offline_findings(offline_findings, scanned).items():
        print(f"ERROR [gp-module] findings for unknown module {name!r}:")
        for f in findings:
            print(f"  {f}")
        print()
        any_error = True

    print("---")
    print(
        f"SUMMARY: {len(clean)} clean, {len(warn_only)} warn-only, "
        f"{len(errored)} with errors (of {len(module_dirs)} scanned)."
    )
    if errored:
        print("Modules with errors: " + ", ".join(errored))

    if not any_module:
        print("No modules with a template.yaml were found.")

    return 1 if any_error else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
