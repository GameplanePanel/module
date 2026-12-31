#!/usr/bin/env bash
# build.sh — build and push Gameplane module bundles to an OCI registry.
#
# Each module lives in <name>/{module.yaml, template.yaml, changelog.yaml, README.md}
# (an icon.png is pushed too when present, but no official module ships
# one). This script wraps `oras push` with the Gameplane media types so the
# operator's pull path can find each layer by its filename annotation.
#
# Usage (from this repository's root; from a Gameplane checkout the script
# is modules/build.sh):
#   ./build.sh push --registry ghcr.io/gameplanepanel/gameplane-modules
#   ./build.sh push --registry localhost:5001 --name minecraft-java --insecure
#   ./build.sh push --registry $REG --plain-http   # all modules, plain-http
#
# Translations: every <name>/locales/<tag>.json except en.json is pushed as an
# extra layer (media type application/vnd.gameplane.module.locale.v1+json,
# file name annotation locales/<tag>.json). en.json is the generated English
# reference and is never shipped. Bundles without locales are unchanged.
#
# Required: oras >= 1.2.0  (https://oras.land/docs/installation)
# For --sign: cosign >= 2.0  (https://docs.sigstore.dev/cosign/installation)
#   Signing stays on cosign's classic signature format
#   (--new-bundle-format=false --use-signing-config=false) because that is what
#   the operator's cosign/v2 verifier reads; the newer Rekor v2 flow also needs
#   a timestamp authority that keyed signing cannot satisfy.

set -euo pipefail

ARTIFACT_TYPE="application/vnd.gameplane.module.v1+json"
MEDIA_METADATA="application/vnd.gameplane.module.metadata.v1+yaml"
MEDIA_TEMPLATE="application/vnd.gameplane.module.template.v1+yaml"
MEDIA_README="application/vnd.gameplane.module.readme.v1+md"
MEDIA_ICON="image/png"
MEDIA_CHANGELOG="application/vnd.gameplane.module.changelog.v1+yaml"
MEDIA_LOCALE="application/vnd.gameplane.module.locale.v1+json"

usage() {
  cat <<USAGE
Usage: $0 push [flags]

Flags:
  --registry <ref>   Registry/repo prefix (e.g. ghcr.io/gameplanepanel/gameplane-modules)   [required]
  --name <name>      Push only this module; fails if there is no such module
                     (default: every module directory)
  --plain-http       Use plain HTTP (for local kind registries)
  --insecure         Skip TLS verification
  --tag-latest       Also tag :latest in addition to module.yaml's version
  --sign             cosign-sign each pushed bundle (keyed; offline by default)
  --tlog-upload      With --sign, also record each signature in the public
                     Rekor transparency log (for official published bundles)

Reads each <name>/module.yaml for the version. The bundle is
pushed to <registry>/<name>:<version>.

With --sign, set COSIGN_PRIVATE_KEY to the PEM private key (and
COSIGN_PASSWORD if it is encrypted); each bundle is signed by its manifest
digest. By default signing is offline (\`--tlog-upload=false\`), which the
operator verifies offline via ModuleSource.spec.verify.key — that keeps
local/air-gapped authoring and the plain-HTTP e2e working without Sigstore
connectivity. Add --tlog-upload for official bundles so the signature is
publicly logged. See docs/module-authoring.md in GameplanePanel/Gameplane.
USAGE
}

# parse_manifest_digest reads `oras push` output on stdin and prints the pushed
# MANIFEST digest, anchoring on oras's authoritative "Digest: sha256:…" summary
# line. Scanning the whole output for the first sha256 token would risk picking
# up a LAYER digest and signing the wrong object. Kept as a function (and
# reachable via the internal `_parse-digest` command) so it can be regression
# tested without a registry — see test-build-sh.sh.
parse_manifest_digest() {
  sed -n 's/^[[:space:]]*Digest:[[:space:]]*\(sha256:[0-9a-f]\{64\}\).*/\1/p' | head -n1
}

cmd="${1:-}"
shift || true
case "$cmd" in
  push) ;;
  # Internal, for tests: read oras output on stdin, print the manifest digest.
  _parse-digest) parse_manifest_digest; exit 0 ;;
  ""|-h|--help) usage; exit 0 ;;
  *) echo "unknown command: $cmd" >&2; usage; exit 2 ;;
esac

REGISTRY=""
TARGET=""
PLAIN_HTTP=""
INSECURE=""
TAG_LATEST=0
SIGN=0
TLOG_UPLOAD=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --registry)   REGISTRY="$2";       shift 2 ;;
    --name)       TARGET="$2";         shift 2 ;;
    --plain-http) PLAIN_HTTP=1;        shift ;;
    --insecure)   INSECURE=1;          shift ;;
    --tag-latest) TAG_LATEST=1;        shift ;;
    --sign)       SIGN=1;              shift ;;
    --tlog-upload) TLOG_UPLOAD=1;      shift ;;
    -h|--help)    usage; exit 0 ;;
    *) echo "unknown flag: $1" >&2; usage; exit 2 ;;
  esac
done

[[ -n "$REGISTRY" ]] || { echo "--registry required" >&2; exit 2; }

# Resolve modules dir from the script's location, so callers can run
# this from anywhere.
MODULES_DIR="$(cd "$(dirname "$0")" && pwd)"

# A module named on the command line must exist: skipping it would exit 0
# having pushed nothing, which reads as a successful publish.
if [[ -n "$TARGET" ]]; then
  for f in module.yaml template.yaml; do
    [[ -f "$MODULES_DIR/$TARGET/$f" ]] || { echo "unknown module '$TARGET': no $TARGET/$f" >&2; exit 1; }
  done
fi

command -v oras >/dev/null || { echo "oras not in PATH" >&2; exit 2; }
if (( SIGN )); then
  command -v cosign >/dev/null || { echo "cosign not in PATH (required for --sign)" >&2; exit 2; }
  [[ -n "${COSIGN_PRIVATE_KEY:-}" ]] || { echo "--sign requires COSIGN_PRIVATE_KEY (PEM private key) in the environment" >&2; exit 2; }
elif (( TLOG_UPLOAD )); then
  echo "--tlog-upload has no effect without --sign" >&2; exit 2
fi

# yaml-grep: extract a top-level YAML scalar by key (poor-man's parser
# good enough for module.yaml — there are no nested mappings or quoted
# colons in the fields we read).
ymv() {
  local file="$1" key="$2"
  awk -v k="^$key:" '$0 ~ k {sub(/^[^:]+:[ \t]*/, ""); gsub(/^["'"'"']|["'"'"']$/, ""); print; exit}' "$file"
}

push_one() {
  local name="$1"
  local dir="$MODULES_DIR/$name"
  local meta="$dir/module.yaml"
  local tmpl="$dir/template.yaml"

  [[ -f "$meta" ]] || { echo "skip $name: no module.yaml" >&2; return 0; }
  [[ -f "$tmpl" ]] || { echo "skip $name: no template.yaml" >&2; return 0; }

  local declared_name version
  declared_name="$(ymv "$meta" name)"
  version="$(ymv "$meta" version)"
  [[ -n "$version" ]]      || { echo "$name: module.yaml is missing version" >&2; return 1; }
  [[ "$declared_name" == "$name" ]] || {
    echo "$name: module.yaml#name=$declared_name does not match directory $name" >&2
    return 1
  }

  local ref="$REGISTRY/$name:$version"
  echo ">> pushing $ref"

  local args=( push )
  [[ -n "$PLAIN_HTTP" ]] && args+=( --plain-http )
  [[ -n "$INSECURE"  ]] && args+=( --insecure )
  args+=( --artifact-type "$ARTIFACT_TYPE" "$ref" )

  # Use a subshell with cd so oras records each layer as just the filename
  # (no leading directory) — that's what the puller expects in the title
  # annotation.
  local layer_args=( "module.yaml:$MEDIA_METADATA" "template.yaml:$MEDIA_TEMPLATE" )
  [[ -f "$dir/README.md" ]] && layer_args+=( "README.md:$MEDIA_README" )
  [[ -f "$dir/icon.png"  ]] && layer_args+=( "icon.png:$MEDIA_ICON"   )

  [[ -f "$dir/changelog.yaml" ]] && layer_args+=( "changelog.yaml:$MEDIA_CHANGELOG" )

  # One layer per translation file; the relative path keeps the
  # "locales/<tag>.json" title annotation. en.json is never shipped.
  local loc
  for loc in "$dir"/locales/*.json; do
    [[ -f "$loc" ]] || continue
    [[ "$(basename "$loc")" == "en.json" ]] && continue
    layer_args+=( "locales/$(basename "$loc"):$MEDIA_LOCALE" )
  done

  # Capture combined output so we can recover the pushed manifest digest
  # for signing; still echo it so the push stays visible in CI logs.
  local out
  out="$( ( cd "$dir" && oras "${args[@]}" "${layer_args[@]}" ) 2>&1 )"
  printf '%s\n' "$out"

  if (( SIGN )); then
    local digest
    digest="$(printf '%s\n' "$out" | parse_manifest_digest)"
    [[ -n "$digest" ]] || { echo "$name: could not parse pushed manifest digest from oras output" >&2; return 1; }
    echo ">> signing $REGISTRY/$name@$digest"
    # cosign reads the key from $COSIGN_PRIVATE_KEY and the passphrase from
    # $COSIGN_PASSWORD. Two modes:
    #   default        keyed + offline (--tlog-upload=false), matching the
    #                  operator's offline keyed verify path (IgnoreTlog/Offline)
    #                  — this is what local authors and the plain-HTTP e2e use.
    #   --tlog-upload  also record the signature in the public Rekor
    #                  transparency log, for official published bundles.
    # --new-bundle-format=false --use-signing-config=false keep cosign on the
    # classic signature/hashedrekord path in both modes: it is the format the
    # operator's cosign/v2 verifier reads, and cosign's newer Rekor v2 flow
    # additionally requires a TSA that keyed signing cannot satisfy.
    local sargs=( sign --key env://COSIGN_PRIVATE_KEY --yes
                  --new-bundle-format=false --use-signing-config=false )
    if (( TLOG_UPLOAD )); then
      echo ">> (recording signature in the public Rekor transparency log)"
    else
      sargs+=( --tlog-upload=false )
    fi
    # --plain-http needs --allow-http-registry (force HTTP); --allow-insecure-
    # registry only skips TLS verification on an HTTPS connection, so against a
    # plain-HTTP registry it errors "server gave HTTP response to HTTPS client"
    # (except for localhost, which go-containerregistry auto-treats as HTTP).
    [[ -n "$PLAIN_HTTP" ]] && sargs+=( --allow-http-registry )
    [[ -n "$INSECURE"  ]] && sargs+=( --allow-insecure-registry )
    cosign "${sargs[@]}" "$REGISTRY/$name@$digest"
  fi

  if (( TAG_LATEST )); then
    local latest="$REGISTRY/$name:latest"
    echo ">> tagging $latest"
    local targs=( tag )
    [[ -n "$PLAIN_HTTP" ]] && targs+=( --plain-http )
    [[ -n "$INSECURE"  ]] && targs+=( --insecure )
    oras "${targs[@]}" "$ref" latest
  fi
}

if [[ -n "$TARGET" ]]; then
  push_one "$TARGET"
  exit 0
fi

# Push every directory that has a module.yaml.
for d in "$MODULES_DIR"/*/; do
  name="$(basename "$d")"
  [[ -f "$d/module.yaml" ]] || continue
  push_one "$name"
done
