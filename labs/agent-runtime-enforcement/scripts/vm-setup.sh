#!/usr/bin/env bash
# Copyright (c) 2026 Zenable, Inc. Start the Shirudo VM and put goose and this rig inside it, because Shirudo
# protects the kernel it runs on. The model stays on the sandbox; QEMU's user
# network reaches the sandbox's loopback as 10.0.2.2.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GOOSE_BIN="$(readlink -f "$(command -v goose)")"

shirudo-lab up
shirudo-lab run 'cat > /usr/local/bin/goose && chmod 0755 /usr/local/bin/goose' < "${GOOSE_BIN}"
tar -C "${HERE}" --exclude=./.venv --exclude=./goose/data --exclude=./goose/state -cf - . \
  | shirudo-lab run 'mkdir -p /root/lab && tar -C /root/lab --no-same-owner -xmf -'
shirudo-lab run "sed -i.bak 's#http://127.0.0.1:11434#http://10.0.2.2:11434#' /root/lab/goose/config/config.yaml"
echo "goose and the lab are in the VM"
