{{- define "qwenpaw.mcpIntranetBaseUrl" -}}
{{- $cfg := get (.Values.global | default dict) "zhiguanMcpIntranet" | default dict -}}
{{- if $cfg.host -}}
{{- $host := toString $cfg.host -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])" -}}
{{- if not (regexMatch (printf "^(10\\.%s|172\\.(1[6-9]|2[0-9]|3[01])|192\\.168)\\.%s\\.%s$" $octet $octet $octet) $host) -}}
{{- fail "global.zhiguanMcpIntranet.host must be an RFC1918 IPv4 address" -}}
{{- end -}}
{{- $port := toString (get $cfg "nodePort") -}}
{{- if not (hasKey $cfg "nodePort") -}}{{- $port = "31080" -}}{{- end -}}
{{- if or (not (regexMatch "^[0-9]{5}$" $port)) (lt (int $port) 30000) (gt (int $port) 32767) -}}
{{- fail "global.zhiguanMcpIntranet.nodePort must be in 30000–32767" -}}
{{- end -}}
{{- printf "http://%s:%s" $host $port -}}
{{- else if hasKey $cfg "nodePort" -}}
{{- fail "global.zhiguanMcpIntranet.nodePort requires host" -}}
{{- end -}}
{{- end -}}

{{- define "qwenpaw.zhiguanMcpConfig" -}}
{{- /* Keep existing parent overrides working; new defaults live in this subchart. */ -}}
{{- $legacy := get (.Values.global | default dict) "zhiguanMcp" | default dict -}}
{{- $mcp := mergeOverwrite (deepCopy .Values.zhiguanMcp) $legacy -}}
{{- $intranet := include "qwenpaw.mcpIntranetBaseUrl" . -}}
{{- if $intranet -}}
  {{- if not $mcp.enabled -}}{{- fail "intranet HTTP requires qwenpaw.zhiguanMcp.enabled" -}}{{- end -}}
  {{- if and $mcp.publicBaseUrl (ne $mcp.publicBaseUrl $intranet) -}}
    {{- fail "clear zhiguanMcp.publicBaseUrl before switching to the managed intranet HTTP endpoint" -}}
  {{- end -}}
  {{- $_ := set $mcp "publicBaseUrl" $intranet -}}
{{- end -}}
{{- $mcp | toYaml -}}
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
