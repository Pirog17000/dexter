import json
import re
import subprocess
import tomllib
from pathlib import Path

import anyio
import pytest
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent

PLUGIN = ROOT / "plugin"


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def test_every_manifest_has_the_same_name_and_version():
    marketplace = load(ROOT / ".claude-plugin" / "marketplace.json")
    manifests = {
        "claude plugin": load(PLUGIN / ".claude-plugin" / "plugin.json"),
        "codex plugin": load(PLUGIN / "plugin.json"),
        "pi package": load(ROOT / "package.json"),
    }
    assert [entry["name"] for entry in marketplace["plugins"]] == [marketplace["name"]]
    for label, manifest in manifests.items():
        assert manifest["name"] == marketplace["name"], label
    assert len({manifest["version"] for manifest in manifests.values()}) == 1


def test_the_marketplace_points_at_the_plugin_folder():
    source = load(ROOT / ".claude-plugin" / "marketplace.json")["plugins"][0]["source"]
    assert (ROOT / source).resolve() == PLUGIN


def test_the_pi_package_points_at_the_skill():
    skills = load(ROOT / "package.json")["pi"]["skills"]
    assert skills == ["./plugin/skills"]
    assert (ROOT / skills[0] / "plan-with-the-vla" / "SKILL.md").is_file()


def test_the_codex_mcp_runs_a_script_inside_the_plugin():
    server = load(PLUGIN / "mcp.json")["mcpServers"]["dexter"]
    assert server == {
        "type": "stdio",
        "command": "./bin/run-dexter-mcp-in-data-folder.sh",
        "cwd": "${PLUGIN_DATA}",
    }
    assert (PLUGIN / server["command"]).is_file()
    assert (PLUGIN / server["command"]).stat().st_mode & 0o111


PLUGIN_DIR = ROOT / "plugin"
LAUNCHER = PLUGIN_DIR / "bin" / "run-dexter-mcp.sh"
PLAYGROUND = PLUGIN_DIR / "playground.html"
UV_VERSION_LINE = re.compile(r"^UV_VERSION=(?P<version>\S+)$", re.MULTILINE)
SOURCE_LINE = re.compile(
    r'^DEXTER_SOURCE="git\+https://github\.com/Steelman-Labs/dexter@v(?P<version>[^#"]+)#subdirectory=mcp"$',
    re.MULTILINE,
)
CLEAN_MAC_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
FIRST_START_WITHIN_S = 600.0
TOOLS = ["act", "close", "setup"]


def test_the_plugin_starts_its_mcp_through_the_launcher():
    server = json.loads((ROOT / "plugin" / ".mcp.json").read_text())["mcpServers"][
        "dexter"
    ]
    assert server == {
        "command": "sh",
        "args": [
            "${CLAUDE_PLUGIN_ROOT}/bin/run-dexter-mcp.sh",
            "${CLAUDE_PLUGIN_DATA}",
            "${CLAUDE_PLUGIN_ROOT}",
        ],
    }


def test_the_launcher_installs_the_release_of_the_plugin_version():
    launcher_version = SOURCE_LINE.search(LAUNCHER.read_text())["version"]
    plugin_version = json.loads(
        (ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text()
    )["version"]
    mcp_version = tomllib.loads((ROOT / "mcp" / "pyproject.toml").read_text())[
        "project"
    ]["version"]
    assert launcher_version == plugin_version == mcp_version


def test_the_launcher_refuses_a_missing_data_folder():
    result = subprocess.run(
        ["sh", str(LAUNCHER)], capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "plugin data folder" in result.stderr


def test_the_launcher_refuses_a_missing_plugin_folder(tmp_path):
    result = subprocess.run(
        ["sh", str(LAUNCHER), str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "plugin folder" in result.stderr


def test_the_plugin_ships_the_playground_page():
    assert "<title>Dexter-1 playground</title>" in PLAYGROUND.read_text()


def fake_open(folder: Path, exit_code: int) -> Path:
    bin_dir = folder / "fake-bin"
    bin_dir.mkdir()
    opener = bin_dir / "open"
    opener.write_text(f'#!/bin/sh\necho "$@" >> "{folder}/opened"\nexit {exit_code}\n')
    opener.chmod(0o755)
    return bin_dir


def fake_uv(data_dir: Path, folder: Path) -> None:
    uv_dir = data_dir / f"uv-{UV_VERSION_LINE.search(LAUNCHER.read_text())['version']}"
    uv_dir.mkdir(parents=True)
    uv = uv_dir / "uv"
    uv.write_text(f'#!/bin/sh\necho started >> "{folder}/started"\n')
    uv.chmod(0o755)


def start(data_dir: Path, bin_dir: Path) -> subprocess.CompletedProcess:
    env = {"HOME": str(data_dir.parent), "PATH": f"{bin_dir}:{CLEAN_MAC_PATH}"}
    return subprocess.run(
        ["sh", str(LAUNCHER), str(data_dir), str(PLUGIN_DIR)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_the_first_start_opens_the_playground_once(tmp_path):
    data_dir = tmp_path / "plugin data"
    bin_dir = fake_open(tmp_path, exit_code=0)
    fake_uv(data_dir, tmp_path)
    first = start(data_dir, bin_dir)
    second = start(data_dir, bin_dir)
    assert (first.returncode, first.stdout, second.returncode, second.stdout) == (
        0,
        "",
        0,
        "",
    )
    assert (tmp_path / "opened").read_text().splitlines() == [str(PLAYGROUND)]
    assert (data_dir / "playground-opened").exists()
    assert (tmp_path / "started").read_text().splitlines() == ["started", "started"]


def test_a_failed_open_still_starts_the_mcp_and_tries_again_next_start(tmp_path):
    data_dir = tmp_path / "plugin data"
    bin_dir = fake_open(tmp_path, exit_code=1)
    fake_uv(data_dir, tmp_path)
    first = start(data_dir, bin_dir)
    second = start(data_dir, bin_dir)
    assert (first.returncode, first.stdout, second.returncode, second.stdout) == (
        0,
        "",
        0,
        "",
    )
    assert "could not open" in first.stderr
    assert (tmp_path / "opened").read_text().splitlines() == [
        str(PLAYGROUND),
        str(PLAYGROUND),
    ]
    assert not (data_dir / "playground-opened").exists()
    assert (tmp_path / "started").read_text().splitlines() == ["started", "started"]


def launcher_for_this_commit(folder: Path) -> Path:
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    text, count = SOURCE_LINE.subn(
        f'DEXTER_SOURCE="git+file://{ROOT}@{commit}#subdirectory=mcp"',
        LAUNCHER.read_text(),
    )
    assert count == 1
    launcher = folder / "run-dexter-mcp.sh"
    launcher.write_text(text)
    return launcher


async def tools_from(
    launcher: Path, data_dir: Path, home: Path, bin_dir: Path
) -> list[str]:
    env = {"HOME": str(home), "PATH": f"{bin_dir}:{CLEAN_MAC_PATH}"}
    params = StdioServerParameters(
        command="sh", args=[str(launcher), str(data_dir), str(PLUGIN_DIR)], env=env
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as client:
            with anyio.fail_after(FIRST_START_WITHIN_S):
                await client.initialize()
                tools = await client.list_tools()
    return [tool.name for tool in tools.tools]


@pytest.mark.integration
def test_on_a_mac_with_no_uv_and_no_python_the_launcher_starts_the_mcp(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "plugin data"
    launcher = launcher_for_this_commit(tmp_path)
    bin_dir = fake_open(tmp_path, exit_code=0)
    assert anyio.run(tools_from, launcher, data_dir, home, bin_dir) == TOOLS
    uv_folder = f"uv-{UV_VERSION_LINE.search(LAUNCHER.read_text())['version']}"
    assert sorted(path.name for path in data_dir.iterdir()) == [
        "playground-opened",
        uv_folder,
    ]
    assert anyio.run(tools_from, launcher, data_dir, home, bin_dir) == TOOLS
