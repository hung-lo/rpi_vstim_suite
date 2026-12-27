"""Deployment scripts, run against a pretend Pi in a temporary folder."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[2] / "scripts"
A, B, C = "a" * 40, "b" * 40, "c" * 40


class Pi:
    """A home folder with releases, and stand-ins for the commands that touch the system."""

    def __init__(self, root):
        self.root = root / "releases_root"
        self.bin = root / "bin"
        self.bin.mkdir()
        self.command("pgrep", 'exit "${SESSION_RUNNING:-1}"')
        self.command("make", "exit 0")
        self.command("python3", f'exec "{sys.executable}" "$@"')
        self.environment = {
            **os.environ,
            "HOME": str(root),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "RPI_VSTIM_RELEASE_ROOT": str(self.root),
        }

    def command(self, name, body, folder=None):
        path = (folder or self.bin) / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def release(self, commit, *, session="exit 0", doctor="exit 0"):
        folder = self.root / "releases" / commit
        shutil.copytree(SCRIPTS, folder / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        (folder / ".venv" / "bin").mkdir(parents=True)
        self.command("python", "exit 0", folder / ".venv" / "bin")
        self.command(
            "rpi-vstim",
            f'case "$1" in doctor) {doctor} ;; *) {session} ;; esac',
            folder / ".venv" / "bin",
        )

    def run(self, script, *arguments, commit=A, **environment):
        return subprocess.run(
            [str(self.root / "releases" / commit / "scripts" / script), *arguments],
            env={**self.environment, **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def current(self):
        link = self.root / "current"
        return link.resolve().name if link.is_symlink() else None


@pytest.fixture
def pi(tmp_path):
    return Pi(tmp_path)


def test_install_switches_and_rollback_returns(pi):
    pi.release(A)
    pi.release(B)
    assert pi.run("install_release.sh", A).returncode == 0
    assert pi.current == A
    installed = pi.run("install_release.sh", B, commit=B)
    assert installed.returncode == 0, installed.stderr
    assert pi.current == B
    assert f"rollback_release.sh {A}" in installed.stdout
    back = pi.run("rollback_release.sh", commit=B)
    assert back.returncode == 0, back.stderr
    assert pi.current == A
    # Without an argument, a second rollback returns to where the first one came from.
    assert pi.run("rollback_release.sh").returncode == 0
    assert pi.current == B


@pytest.mark.parametrize("broken", [{"session": "exit 1"}, {"doctor": "exit 2"}])
def test_a_failing_release_is_never_used(pi, broken):
    pi.release(A)
    pi.release(B, **broken)
    assert pi.run("install_release.sh", A).returncode == 0
    assert pi.run("install_release.sh", B, commit=B).returncode != 0
    assert pi.current == A


def test_nothing_changes_during_a_session_or_without_a_release(pi):
    pi.release(A)
    pi.release(B)
    assert pi.run("install_release.sh", A).returncode == 0
    busy = pi.run("install_release.sh", B, commit=B, SESSION_RUNNING="0")
    assert busy.returncode != 0 and "session is running" in busy.stderr
    assert pi.run("rollback_release.sh").returncode != 0
    assert "not installed" in pi.run("rollback_release.sh", C).stderr
    assert "40-character" in pi.run("rollback_release.sh", "../../x").stderr
    assert pi.current == A


@pytest.fixture
def checkout(tmp_path, pi):
    """A small Git repository whose `ssh` runs commands on the pretend Pi."""
    if shutil.which("git") is None:
        pytest.skip("needs git")
    folder = tmp_path / "checkout"
    shutil.copytree(SCRIPTS, folder / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "code.txt").write_text("one\n")

    def git(*arguments):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        result = subprocess.run(
            ["git", *identity, *arguments], cwd=folder, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "one")
    # The last argument is the remote command; the readiness check needs a real Pi.
    pi.command(
        "ssh",
        'for command in "$@"; do :; done\n'
        'case "$command" in *device-tree*) exit "${PI_NOT_READY:-0}" ;; esac\n'
        'case "$command" in *install_release.sh*) echo "$command" >>"$HOME/installs"; exit 0 ;; esac\n'
        'exec bash -c "$command"',
    )

    def deploy(*arguments, **environment):
        return subprocess.run(
            [str(folder / "scripts" / "deploy_pi5.sh"), *arguments, "pi@test"],
            env={**pi.environment, "PYTHON": "true", **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    return folder, git, deploy


def test_deploy_sends_only_the_commit(checkout, pi, tmp_path):
    folder, git, deploy = checkout
    commit = git("rev-parse", "HEAD")
    (folder / "code.txt").write_text("uncommitted\n")
    refused = deploy()
    assert refused.returncode == 1 and "uncommitted changes" in refused.stderr
    assert not pi.root.exists()
    assert deploy("--allow-dirty", "--dry-run").returncode == 0
    assert not pi.root.exists()

    result = deploy("--allow-dirty")
    assert result.returncode == 0, result.stderr
    release = pi.root / "releases" / commit
    assert (release / "code.txt").read_text() == "one\n"
    # Sessions of a release record this commit, as there is no Git history to ask.
    assert (release / ".source-commit").read_text() == commit + "\n"
    assert commit in (tmp_path / "installs").read_text()
    # Sending the same commit again keeps the installed copy.
    (release / "marker").touch()
    assert deploy("--allow-dirty").returncode == 0
    assert (release / "marker").exists()
    assert [path.name for path in release.parent.iterdir()] == [commit]


def test_deploy_stops_when_the_pi_or_the_tests_are_not_ready(checkout, pi):
    _folder, _git, deploy = checkout
    assert "nothing was changed" in deploy(PI_NOT_READY="1").stderr
    assert deploy(PYTHON="false").returncode != 0
    assert not pi.root.exists()


def test_monitor_sync_adds_images_and_deletes_nothing(tmp_path):
    if shutil.which("rsync") is None:
        pytest.skip("needs rsync")
    script = str(SCRIPTS / "sync_monitor_assets.sh")
    assert subprocess.run([script], capture_output=True, check=False).returncode == 2
    target = tmp_path / "images"
    target.mkdir()
    (target / "own.txt").touch()
    subprocess.run([script, "--dry-run", str(target)], check=True, capture_output=True)
    assert [path.name for path in target.iterdir()] == ["own.txt"]
    subprocess.run([script, str(target)], check=True, capture_output=True)
    assert len(list(target.glob("*.png"))) == 2800
    assert (target / "own.txt").exists()


def test_hardware_report_is_saved_under_an_ignored_name(tmp_path, pi):
    pi.command("ssh", "echo == identity ==")
    output = tmp_path / "report.txt"
    command = [str(SCRIPTS / "collect_hardware_report.sh"), "pi@test", str(output)]
    assert subprocess.run(command, env=pi.environment, check=False).returncode == 0
    assert output.read_text() == "== identity ==\n"
    assert subprocess.run(command, env=pi.environment, check=False).returncode == 1
    pi.command("ssh", "exit 255")
    command[-1] = str(tmp_path / "failed.txt")
    assert subprocess.run(command, env=pi.environment, check=False).returncode != 0
    assert not list(tmp_path.glob("failed*"))
