from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from shellmate.cli.main import app

runner = CliRunner()


@pytest.fixture
def cli_env(tmp_path):
    """Isolated config + data dir + a real git project."""
    conf = tmp_path / "config.toml"
    conf.write_text(f'data_dir = "{tmp_path / "data"}"\n')
    repo = tmp_path / "myproj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return str(conf), str(repo)


def test_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0 and "shellmate 0.1" in result.output


def test_init_creates_config_and_data_dir(tmp_path):
    target = tmp_path / "cfg" / "config.toml"
    result = runner.invoke(app, ["init", "--path", str(target)])
    assert result.exit_code == 0
    assert target.exists()


def test_full_cli_flow_submit_and_inspect(cli_env):
    conf, repo = cli_env
    r = runner.invoke(app, ["-c", conf, "project", "add", repo, "--agent", "mock"])
    assert r.exit_code == 0 and "registered" in r.output

    r = runner.invoke(app, ["-c", conf, "project", "list"])
    assert "myproj" in r.output

    r = runner.invoke(app, ["-c", conf, "task", "submit", "myproj", "do the thing",
                            "--title", "First task"])
    assert r.exit_code == 0 and "queued task_" in r.output

    r = runner.invoke(app, ["-c", conf, "task", "list"])
    assert "[PENDING] First task" in r.output

    r = runner.invoke(app, ["-c", conf, "status"])
    assert r.exit_code == 0 and "pending=1" in r.output

    r = runner.invoke(app, ["-c", conf, "run", "list"])
    assert "no runs" in r.output


def test_project_add_rejects_non_repo(cli_env, tmp_path):
    conf, _ = cli_env
    bare = tmp_path / "notrepo"
    bare.mkdir()
    r = runner.invoke(app, ["-c", conf, "project", "add", str(bare)])
    assert r.exit_code != 0
