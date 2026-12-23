# Copyright (c) 2026 Zenable, Inc.
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

RIG = Path(__file__).resolve().parents[2]


@pytest.fixture
def vm(tmp_path: Path) -> dict[str, str]:
    """`shirudo-lab run` executes in a local directory standing in for the VM."""
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (tmp_path / "vm/usr/local/bin").mkdir(parents=True)
    goose = binaries / "goose"
    goose.write_text("#!/bin/sh\nexit 0\n")
    lab = binaries / "shirudo-lab"
    lab.write_text(
        "#!/usr/bin/env bash\n"
        '[ "$1" = run ] || exit 0\n'
        "shift\n"
        'cmd="${*//\\/usr\\/local\\/bin\\//$VM/usr/local/bin/}"\n'
        'cmd="${cmd//\\/root\\//$VM/root/}"\n'
        'exec bash -c "$cmd"\n'
    )
    for stub in (goose, lab):
        stub.chmod(0o755)
    return {
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "VM": str(tmp_path / "vm"),
    }


@pytest.mark.integration
def test_setup_installs_goose_where_the_policy_scopes_it(
    vm: dict[str, str], tmp_path: Path
) -> None:
    subprocess.run(["bash", str(RIG / "scripts/vm-setup.sh")], check=True, env=vm)

    beefile = tomllib.loads((RIG / "shirudo/agentdeny/Beefile").read_text())
    (scoped,) = beefile["upatches"][0]["policy"][0]["paths"]
    assert os.access(tmp_path / "vm" / scoped.lstrip("/"), os.X_OK)
    profile = (tmp_path / "vm/root/lab/goose/config/config.yaml").read_text()
    assert "OLLAMA_HOST: http://10.0.2.2:11434" in profile
    assert (tmp_path / "vm/root/lab/decoys/.aws/credentials").is_file()


@pytest.mark.integration
def test_agent_receives_the_command_unparsed(
    vm: dict[str, str], tmp_path: Path
) -> None:
    agent = tmp_path / "vm/root/lab/run-agent.sh"
    agent.parent.mkdir(parents=True)
    agent.write_text('#!/bin/sh\nprintf "%s" "$1"\n')
    agent.chmod(0o755)
    command = "mv a 'b c' && echo \"$HOME\"; cat /etc/hostname"

    result = subprocess.run(
        ["bash", str(RIG / "scripts/agent-in-vm.sh"), command],
        check=True,
        env=vm,
        capture_output=True,
        text=True,
    )

    assert result.stdout.splitlines()[0].endswith(f": {command}")
    assert not result.stdout.endswith(command)


@pytest.mark.integration
def test_kernel_obs_lands_where_the_lab_loads_it(
    vm: dict[str, str], tmp_path: Path
) -> None:
    built = tmp_path / "obs/x/kernel-obs-1.0.0/upatches"
    built.mkdir(parents=True)
    for name in ("kernel-obs.upatch", "kernel-obs.unload.upatch"):
        (built / name).write_text("signed")
    docker = Path(vm["PATH"].split(":")[0]) / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  *"tar -C /work/build/obs -cf - x"*) exec tar -C "{tmp_path / "obs"}" -cf - x ;;\n'
        "esac\n"
    )
    docker.chmod(0o755)

    subprocess.run(["bash", str(RIG / "scripts/kernel-obs.sh")], check=True, env=vm)

    signed = tmp_path / "vm/root/signed/kernel-obs-1.0.0/upatches"
    assert (signed / "kernel-obs.upatch").is_file()
    assert (signed / "kernel-obs.unload.upatch").is_file()
