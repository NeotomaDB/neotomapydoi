import os
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parent.parent / "entrypoint.sh"


def run(tmp_path, args=(), **env):
    """Run the entrypoint with `python` replaced by a script that echoes its arguments."""
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\necho "$@"\n')
    stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", **env}
    return subprocess.run(["bash", str(ENTRYPOINT), *args], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("environment,mode,expected", [
    ("prod", "execute", "scripts/update_changed.py --execute --production --auto"),
    ("prod", "report", "scripts/update_changed.py --production --auto"),
    ("dev", "execute", "scripts/update_changed.py --execute --auto"),
])
def test_update_task(tmp_path, environment, mode, expected):
    result = run(tmp_path, ["--auto"], TASK="update", NEOTOMA_ENVIRONMENT=environment, UPDATE_MODE=mode)
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("env", [{}, {"NEOTOMA_ENVIRONMENT": "prod", "UPDATE_MODE": "send"}])
def test_update_task_refuses_unclear_settings(tmp_path, env):
    result = run(tmp_path, TASK="update", **env)
    assert result.returncode == 2
    assert "update_changed" not in result.stdout
