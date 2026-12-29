#!/usr/bin/env bash
# Copyright (c) 2026 Zenable, Inc.
# Alice's side of the Person Server, from the shell. The page at
# https://person-server.localhost shows the same things and has the same buttons.
#
#   ./person.sh requests          what is waiting for Alice to decide
#   ./person.sh approve           say yes to everything waiting
#   ./person.sh deny              say no to everything waiting
#   ./person.sh revoke lab-agent  stop an agent from acting for Alice
#   ./person.sh log               every token given out: where for, what for, and who asked
set -euo pipefail
cd "$(dirname "$0")"

server=https://person-server.localhost
as_alice() { curl --silent --show-error --fail --cacert certs/cert.pem --user alice:lab "$@"; }

case "${1:-}" in
  requests) as_alice "${server}/requests" | jq . ;;
  approve | deny)
    for id in $(as_alice "${server}/requests" | jq -r '.[].id'); do
      as_alice --request POST "${server}/requests/${id}/$1" | jq -c .
    done
    ;;
  revoke) as_alice --request POST "${server}/agents/$2/revoke" | jq -c . ;;
  log)
    as_alice "${server}/log" | jq -r '.[]
      | "\(.issued) for \(.for)" + (if .scope then ", \(.scope)" else "" end),
        "    " + (.chain | join(" -> "))'
    ;;
  *) sed -n '3,10p' "$0" && exit 2 ;;
esac
