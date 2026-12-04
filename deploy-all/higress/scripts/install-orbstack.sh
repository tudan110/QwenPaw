#!/usr/bin/env bash
# Local child-chart acceptance only; never select a context from your kubeconfig default.
set -euo pipefail
bundle=$(cd "${1:?usage: install-orbstack.sh AMD64_BUNDLE_DIR}" && pwd)
namespace=zg-agent-test
release=zg-agent-test
kubectl --context orbstack get node -o jsonpath='{range .items[*]}{.status.nodeInfo.architecture}{"\n"}{end}' | grep -qx amd64
(
  cd "$bundle"
  if command -v sha256sum >/dev/null; then sha256sum -c SHA256SUMS; else shasum -a 256 -c SHA256SUMS; fi
)
charts=("$bundle"/chart/*.tgz)
[[ ${#charts[@]} == 1 && -f ${charts[0]} ]] || { echo 'Expected exactly one packaged agent chart' >&2; exit 1; }
for archive in "$bundle"/images/*.tar.gz; do
  docker --context orbstack load -i "$archive"
done
helm --kube-context orbstack upgrade --install "$release" "${charts[0]}" \
  --namespace "$namespace" --create-namespace --wait --timeout 8m
