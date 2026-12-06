#!/usr/bin/env bash
# Publish a release from a workstation: the same steps as .github/workflows/release.yml
# for when GitHub Actions cannot run (docs/RELEASING.md "Without Actions", ADR 0106).
#
#   tools/release-local.sh v0.1.0-beta.2
#
# Needs: the tag pushed, Docker with buildx (amd64 is emulated on an arm64 machine),
# `gh` logged in with the write:packages scope (`gh auth refresh -s write:packages`), and
# the release key seed at $SELFMCP_RELEASE_SEED (default ~/.selfmcp-release/release.seed).
# Never prints the token or the seed.
set -euo pipefail

TAG="${1:?usage: tools/release-local.sh vX.Y.Z[-beta.N]}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SEED="${SELFMCP_RELEASE_SEED:-$HOME/.selfmcp-release/release.seed}"
PLATFORMS="${SELFMCP_RELEASE_PLATFORMS:-linux/amd64,linux/arm64}"
REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
OWNER="$(printf '%s' "${REPO%%/*}" | tr '[:upper:]' '[:lower:]')"
FEED="ghcr.io/$OWNER/selfmcp-feed"
WORK="$ROOT/build/release-local/$TAG"
cd "$ROOT"

say() { printf '\n== %s\n' "$*"; }
py() { uv run python tools/release.py "$@"; }

info="$(python3 tools/release.py tag-info "$TAG")"
VERSION="$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);print(d.get("version",""))' "$info")"
CHANNEL="$(python3 -c 'import json,sys;d=json.loads(sys.argv[1]);print(d.get("channel",""))' "$info")"
[ -n "$VERSION" ] || { echo "$info"; exit 1; }
[ -f "$SEED" ] || { echo "no release key seed at $SEED"; exit 1; }
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || { echo "tag $TAG does not exist"; exit 1; }
git ls-remote --exit-code --tags origin "$TAG" >/dev/null || { echo "push the tag first"; exit 1; }

rm -rf "$WORK" && mkdir -p "$WORK/digests"
SRC="$WORK/src"
git worktree add --detach "$SRC" "$TAG" >/dev/null
trap 'git worktree remove --force "$SRC" >/dev/null 2>&1 || true' EXIT

say "registry login (gh token, write:packages)"
gh auth token | docker login ghcr.io -u "$OWNER" --password-stdin >/dev/null
docker buildx inspect selfmcp-release >/dev/null 2>&1 \
  || docker buildx create --name selfmcp-release --driver docker-container >/dev/null

say "$TAG -> version $VERSION, channel $CHANNEL, platforms $PLATFORMS"
for c in app vaultd updater backup runner-python runner-node egress-proxy cloud front-caddy telemetry-collector; do
  case "$c" in vaultd) f=packages/vaultd/Dockerfile ;; *) f="deploy/images/$c.Dockerfile" ;; esac
  [ -f "$SRC/$f" ] || { echo "skip $c (no $f in $TAG)"; continue; }
  say "image $c"
  extra=()
  # runner-node is built FROM runner-python: use the one just pushed for this tag
  [ "$c" = runner-node ] && extra=(--build-arg "RUNNER_PYTHON_IMAGE=$(cat "$WORK/digests/runner-python")")
  docker buildx build ${extra[@]+"${extra[@]}"} --builder selfmcp-release --platform "$PLATFORMS" --provenance=false \
    --label "org.opencontainers.image.source=https://github.com/$REPO" \
    --label "org.opencontainers.image.version=$VERSION" \
    --label "org.opencontainers.image.licenses=AGPL-3.0-only" \
    -f "$SRC/$f" -t "ghcr.io/$OWNER/selfmcp-$c:$TAG" \
    --metadata-file "$WORK/meta-$c.json" --push "$SRC"
  digest="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["containerimage.digest"])' "$WORK/meta-$c.json")"
  echo "ghcr.io/$OWNER/selfmcp-$c@$digest" > "$WORK/digests/$c"
done

say "third-party mirrors"
(cd "$SRC" && py mirror-plan --third-party deploy/release-images.json --owner "$OWNER") > "$WORK/plan.json"
python3 - "$WORK" <<'PY'
import json, subprocess, sys
work = sys.argv[1]
plan, out = json.load(open(f"{work}/plan.json")), {}
for comp, step in plan.items():
    repo = step["to"].split("@")[0]
    subprocess.run(["docker", "buildx", "imagetools", "create", "-t", f"{repo}:mirror",
                    step["from"]], check=True)
    meta = subprocess.run(["docker", "buildx", "imagetools", "inspect", f"{repo}:mirror",
                           "--format", "{{json .Manifest}}"], check=True,
                          capture_output=True, text=True).stdout
    out[comp] = f"{repo}@{json.loads(meta)['digest']}"
json.dump(out, open(f"{work}/third-party.json", "w"), indent=1, sort_keys=True)
PY

say "previous release from $FEED:alpha"
prev=()
if docker pull -q "$FEED:alpha" >/dev/null 2>&1; then
  cid="$(docker create "$FEED:alpha" /nonexistent)"
  docker cp "$cid:/release.json" "$WORK/prev.json" >/dev/null
  docker rm -f "$cid" >/dev/null
  prev=(--previous "$WORK/prev.json")
  python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print("previous:",d["version"],"seq",d["seq"])' "$WORK/prev.json"
elif [ "$(gh release list --limit 1 --json tagName --jq length)" != 0 ]; then
  echo "releases exist but the feed is unreadable: refusing to restart at seq 1"; exit 1
else
  prev=(--first); echo "first release"
fi

say "release.json"
python3 - "$WORK" <<'PY'
import json, pathlib, sys
work = pathlib.Path(sys.argv[1])
imgs = {p.name: p.read_text().strip() for p in (work / "digests").iterdir()}
imgs["orchestrator"] = imgs["app"]
(work / "images.json").write_text(json.dumps(imgs, indent=1, sort_keys=True))
PY
docker run --rm --network none --entrypoint sh "$(cat "$WORK/digests/app")" -c \
  'cat /app/release-digests.json 2>/dev/null || echo "{}"' > "$WORK/release-digests.json"
(cd "$SRC" && py notes --tag "$TAG" --out "$WORK/notes.md" \
  && py build --version "$VERSION" --channel "$CHANNEL" "${prev[@]}" \
       --images "$WORK/images.json" --third-party "$WORK/third-party.json" \
       --digests "$WORK/release-digests.json" --min-from 0 --changelog "$WORK/notes.md" \
       --out "$WORK/release.json" \
  && py sign --release "$WORK/release.json" --seed-file "$SEED" \
       --out "$WORK/release.json.minisig" \
  && py verify --release "$WORK/release.json" --signature "$WORK/release.json.minisig" \
       --key deploy/release-keys/release.pub)

say "feed image"
mkdir -p "$WORK/feed" && cp "$WORK/release.json" "$WORK/release.json.minisig" "$WORK/feed/"
printf 'FROM scratch\nCOPY release.json release.json.minisig /\n' > "$WORK/feed/Dockerfile"
tags=(-t "$FEED:$TAG" -t "$FEED:alpha")
[ "$CHANNEL" = stable ] && tags+=(-t "$FEED:stable")
docker buildx build --builder selfmcp-release --platform linux/amd64,linux/arm64 \
  --provenance=false --label "org.opencontainers.image.source=https://github.com/$REPO" \
  "${tags[@]}" --push "$WORK/feed"

say "GitHub Release"
{
  cat "$WORK/notes.md"; echo; echo "### Images"; echo; echo '```json'
  python3 -c 'import json,sys;print(json.dumps(json.load(open(sys.argv[1]))["images"],indent=1,sort_keys=True))' "$WORK/release.json"
  echo '```'
} > "$WORK/body.md"
flags=(--title "SelfMCP $TAG" --notes-file "$WORK/body.md")
[ "$CHANNEL" = stable ] && flags+=(--latest) || flags+=(--prerelease)
if gh release view "$TAG" >/dev/null 2>&1; then
  gh release upload "$TAG" "$WORK/release.json" "$WORK/release.json.minisig" --clobber
  gh release edit "$TAG" "${flags[@]}"
else
  gh release create "$TAG" "$WORK/release.json" "$WORK/release.json.minisig" --verify-tag "${flags[@]}"
fi
say "done: $(gh release view "$TAG" --json url --jq .url)"
