#!/usr/bin/env bash
# Copyright (c) 2026 Zenable, Inc.
# One certificate for the lab's three https addresses, made on this machine and good
# for a month. agent.py and the containers trust the file itself. Chromium is told to
# trust it here, for this user only.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p certs
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 30 \
  -subj "/CN=AAuth lab" \
  -addext "subjectAltName=DNS:person-server.localhost,DNS:relay.localhost,DNS:echo.localhost" \
  -addext "keyUsage=critical,digitalSignature,keyCertSign" \
  -keyout certs/key.pem -out certs/cert.pem 2>/dev/null

browser="${HOME}/.pki/nssdb"
mkdir -p "${browser}"
certutil -d "sql:${browser}" -L >/dev/null 2>&1 || certutil -d "sql:${browser}" -N --empty-password
certutil -d "sql:${browser}" -D -n "AAuth lab" 2>/dev/null || true
certutil -d "sql:${browser}" -A -t C,, -n "AAuth lab" -i certs/cert.pem
echo "certs/cert.pem is ready, and Chromium trusts it"
