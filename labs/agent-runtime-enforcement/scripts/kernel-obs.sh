#!/usr/bin/env bash
# Copyright (c) 2026 Zenable, Inc. Build and sign Shirudo's observe-only kernel-obs package with the same key
# as agentdeny, and copy it into the VM. The source ships with Shirudo in the
# VM's build container; it has a decoders/ folder, which `shirudo-lab sign`
# does not copy, so this script runs the same signing steps itself.
set -euo pipefail

docker exec --user op shirudo-lab bash -c '
  set -euo pipefail
  cd /work
  export PATH="${PWD}:${PWD}/tools/shirudo-build:${PATH}"
  ulimit -l unlimited
  rm -rf build/obs && mkdir -p build/obs
  cp -a upatches/kernel-obs build/obs/kernel-obs
  ln -sfn /work/vendor build/obs/kernel-obs/vendor
  cp --update=none bpf/lib/*.h build/obs/kernel-obs/
  cd build/obs
  shirudo bpm build kernel-obs --version 1.0.0 --keys-dir /tmp/shirudo-test-vm-private-1500/operator-keys/keys
  mkdir -p x
  zstd -dc kernel-obs-1.0.0.bee 2>/dev/null | tar x -C x || tar xf kernel-obs-1.0.0.bee -C x
'
docker exec --user op shirudo-lab tar -C /work/build/obs -cf - x \
  | shirudo-lab run 'mkdir -p /root/signed && tar -C /root/signed --strip-components=1 -xf -'
shirudo-lab run 'ls /root/signed/kernel-obs-1.0.0/upatches'
