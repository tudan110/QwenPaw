{{- define "qwenpaw.zhiguanMcpConfig" -}}
{{- /* Keep existing parent overrides working; new defaults live in this subchart. */ -}}
{{- $legacy := get (.Values.global | default dict) "zhiguanMcp" | default dict -}}
{{- mergeOverwrite (deepCopy .Values.zhiguanMcp) $legacy | toYaml -}}
{{- end -}}

{{- define "qwenpaw.zhiguanMcpEnv" -}}
{{- $mcp := fromYaml (include "qwenpaw.zhiguanMcpConfig" .) -}}
- name: QWENPAW_MCP_GATEWAY_SECRET
  valueFrom:
    secretKeyRef: {name: zg-mcp-gateway, key: gateway-secret}
- name: QWENPAW_MCP_INTERNAL_KEY
  valueFrom:
    secretKeyRef: {name: zg-mcp-gateway, key: internal-key}
- name: QWENPAW_MCP_AUTH_INNER_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ $mcp.platformAuth.secretName | quote }}
      key: {{ $mcp.platformAuth.secretKey | quote }}
      optional: {{ not $mcp.platformAuth.required }}
- {name: QWENPAW_MCP_TOKEN_MINT_MODE, value: inner}
- name: QWENPAW_MCP_AUTH_INNER_URL
  value: {{ printf "http://%s.%s.svc.cluster.local:%d" $mcp.platformAuth.service .Release.Namespace (int $mcp.platformAuth.port) | quote }}
- name: QWENPAW_MCP_MENU_BASE_URL
  value: {{ printf "http://%s.%s.svc.cluster.local:%d" $mcp.platformGateway.service .Release.Namespace (int $mcp.platformGateway.port) | quote }}
- name: QWENPAW_MCP_PUBLIC_BASE_URL
  value: {{ $mcp.publicBaseUrl | quote }}
- {name: QWENPAW_MCP_EXTERNAL_SERVER, value: zhiguan}
- name: QWENPAW_MCP_PER_USER_URL_PREFIXES
  value: {{ printf "http://higress-gateway.%s.svc.cluster.local/mcp-servers/" .Release.Namespace | quote }}
- {name: QWENPAW_MCP_TOOL_GATE_FILE, value: /app/mcp-gateway/tool_gate.yaml}
{{- with $mcp.browserOrigins }}
- name: QWENPAW_BROWSER_ORIGINS
  value: {{ . | quote }}
{{- end }}
{{- end }}
