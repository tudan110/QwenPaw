#!/usr/bin/env bash
# Build the derived gateway and export exactly the images consumed by the chart.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
rev=$(git -C "$root" rev-parse HEAD)
version=${1:?usage: package.sh CHART_VERSION [--check]}
check=${2:-}
[[ $# -le 2 && ( -z $check || $check == --check ) ]] || { echo 'usage: package.sh CHART_VERSION [--check]' >&2; exit 1; }
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ]] || { echo 'invalid Chart version' >&2; exit 1; }
out="$here/dist/cnos-inoe-agent-${version}-amd64"
mkdir -p "$here/dist"
[[ $check == --check || ! -e $out ]] || { echo "refusing to overwrite $out" >&2; exit 1; }
work=$(mktemp -d "$here/dist/.bundle.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
chart=$("$here/../helm/package-cnos-inoe-agent.sh")
[[ $(basename "$chart") == "cnos-inoe-agent-$version.tgz" ]] || {
  echo "Requested Chart $version, but the canonical source produced $(basename "$chart")" >&2
  exit 1
}
helm template cnos-inoe-agent "$chart" \
  --namespace agent-package-check --include-crds > "$work/rendered.yaml"
gateway=$(python3 "$here/scripts/prepare-gateway-image.py" "$work/gateway-image")
python3 - "$work/rendered.yaml" "$gateway" > "$work/refs" <<'PYREFS'
import sys
import yaml

expected = ('qwenpaw', 'digital-workforce-portal', 'higress-gateway', 'higress-core', 'discovery')
apps = {'pvc-layout-bootstrap': 'qwenpaw', 'managed-seed-sync': 'qwenpaw'}
images = {}
for doc in yaml.safe_load_all(open(sys.argv[1])):
    if not doc or doc['kind'] not in ('Deployment', 'DaemonSet', 'StatefulSet'):
        continue
    pod = doc['spec']['template']['spec']
    for container in pod['containers'] + pod.get('initContainers', []):
        name, ref = container['name'], container['image']
        component = apps.get(name, name)
        allowed_policies = ('IfNotPresent', 'Never') if component in expected[:2] else ('Never',)
        if component not in expected or container['imagePullPolicy'] not in allowed_policies:
            sys.exit(f'Unexpected container or pull policy: {name} {ref}')
        if images.setdefault(component, ref) != ref:
            sys.exit(f'Multiple images for {component}: {images[component]}, {ref}')
if set(images) != set(expected):
    sys.exit(f'Unexpected packaged image set: {images}')
if images['higress-gateway'] != sys.argv[2]:
    sys.exit(f"Chart gateway {images['higress-gateway']} does not match build {sys.argv[2]}")
for component in expected:
    print(images[component])
PYREFS
if [[ $check == --check ]]; then
  printf 'Chart: %s\n' "$chart"
  cat "$work/refs"
  exit 0
fi
refs=()
while IFS= read -r ref; do refs+=("$ref"); done < "$work/refs"
for ref in "${refs[0]}" "${refs[1]}"; do
  if [[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref") != "$rev" ]]; then
    echo "$ref missing or not built from $rev; see README" >&2
    exit 1
  fi
done
# Require a local base; packaging must not silently select an upstream image.
docker image inspect "${gateway%-zg-*}" >/dev/null
docker buildx build --platform linux/amd64 --network=none --load \
  -t "$gateway" "$work/gateway-image"
bundle="$work/bundle"
mkdir -p "$bundle/chart" "$bundle/images"
cp "$chart" "$bundle/chart/"
printf 'chart_version=%s\nqwenpaw_revision=%s\nplatform=linux/amd64\n' "$version" "$rev" > "$bundle/ARTIFACTS.txt"
files=(qwenpaw digital-workforce-portal higress-gateway higress-controller higress-pilot)
for i in "${!refs[@]}"; do
  ref=${refs[$i]}
  actual=$(docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$ref")
  [[ $actual == 'linux/amd64 sha256:'* ]] || { echo "wrong architecture: $ref $actual" >&2; exit 1; }
  filename="${files[$i]}-amd64.tar.gz"
  docker save "$ref" | gzip -1 > "$bundle/images/$filename"
  gzip -t "$bundle/images/$filename"
  printf '%s %s %s\n' "$filename" "$ref" "$actual" >> "$bundle/ARTIFACTS.txt"
done
(
  cd "$bundle"
  if command -v sha256sum >/dev/null; then sha256sum chart/*.tgz images/*.tar.gz ARTIFACTS.txt;
  else shasum -a 256 chart/*.tgz images/*.tar.gz ARTIFACTS.txt; fi > SHA256SUMS
)
mv "$bundle" "$out"
printf 'Bundle: %s\n' "$out"
