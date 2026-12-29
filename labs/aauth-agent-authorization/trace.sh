#!/usr/bin/env bash
# Copyright (c) 2026 Zenable, Inc.
# The newest trace the agent started: one line per hop in time order (which
# service did what, and how it answered), and under each hop the AAuth claims
# that hop put on its span, so the tokens are read here as well as in Jaeger.
# The gateway is shown where it decides something, in front of the two resources.
# Every party sends its spans in its own batch, once a second.
set -euo pipefail
sleep 3
until curl -s "http://127.0.0.1:16686/api/traces?service=agent&limit=1" | jq -e '.data | length > 0' >/dev/null; do sleep 1; done
curl -s "http://127.0.0.1:16686/api/traces?service=agent&limit=50" | jq -r '
  def tag($k): [.tags[] | select(.key == $k) | .value][0];
  .data | max_by(.spans | map(.startTime) | min) as $t
  | $t.spans
  | sort_by(.startTime)[]
  | select(tag("listener") != "person-server")
  | ($t.processes[.processID].serviceName) as $svc
  | (if tag("span.kind") == "client" then "\(tag("http.method")) \(tag("http.url"))"
     elif $svc == "agentgateway" then "\(tag("http.method")) \(tag("http.path")) on \(tag("http.host"))"
     else .operationName end) as $what
  | (tag("http.status_code") // tag("http.status") // "" | tostring) as $status
  | (($svc + " " * 14 | .[:14]) + $what + " " * ([52 - ($what | length), 1] | max) + $status | sub(" +$"; "")),
    (.tags[] | select(.key | startswith("aauth.")) | "                \(.key) = \(.value)")'
