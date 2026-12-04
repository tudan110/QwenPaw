#!/usr/bin/env bash
# Local only: simulate the existence of the platform gateway Service, not SSO or real tool data.
set -euo pipefail
kube=(kubectl --context orbstack -n zg-agent-test)
if "${kube[@]}" get svc gateway >/dev/null 2>&1; then
  owner=$("${kube[@]}" get svc gateway -o jsonpath='{.spec.selector.app}')
  [[ $owner == zg-test-platform ]] || { echo 'Refusing to replace a non-fixture gateway Service' >&2; exit 1; }
fi
image=$("${kube[@]}" get deploy qwenpaw -o jsonpath='{.spec.template.spec.containers[?(@.name=="qwenpaw")].image}')
[[ $image == qwenpaw:higress-* ]] || { echo 'Install the agent test chart first' >&2; exit 1; }
cat <<YAML | "${kube[@]}" apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: zg-test-platform
spec:
  replicas: 1
  selector:
    matchLabels: {app: zg-test-platform}
  template:
    metadata:
      labels:
        app: zg-test-platform
        app.kubernetes.io/name: inoe-system-gateway
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsUser: 10001
        runAsGroup: 10001
        runAsNonRoot: true
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: gateway-fixture
          image: $image
          imagePullPolicy: Never
          command: [python3, -B, -m, http.server, '8080', --directory, /tmp]
          ports: [{containerPort: 8080}]
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
---
apiVersion: v1
kind: Service
metadata:
  name: gateway
spec:
  type: ClusterIP
  selector: {app: zg-test-platform}
  ports: [{name: http, port: 8080, targetPort: 8080}]
YAML
"${kube[@]}" rollout status deploy/zg-test-platform --timeout=90s
