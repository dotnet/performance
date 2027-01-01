import io
import json
import subprocess
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import dotnet
import prepare_msbuild_inputs as preparation
from channel_map import ChannelMap
from compose_msbuild_sdk import sha512
from msbuild_catalog import ASSET_DEFINITIONS


VERSION = ChannelMap.get_target_framework_moniker("main").removeprefix("net") + ".100"
SCENARIO = "net8-console-app-rebuild-dotnet"


def test_assets_download_exact_catalog_versions_once_and_record_checksums(tmp_path, monkeypatch):
    monkeypatch.setattr(preparation.shutil, "which", lambda _: "az")
    calls = []

    def download(command, **kwargs):
        calls.append(command)
        assert kwargs["env"]["AZURE_DEVOPS_EXT_PAT"] == "test-feed-token"
        assert kwargs["env"]["AZURE_DEVOPS_EXT_INTERACTIVE"] == "false"
        assert "test-feed-token" not in command
        destination = Path(command[command.index("--path") + 1])
        (destination / "Net8ConsoleApp.zip").write_bytes(b"workload")

    monkeypatch.setattr(subprocess, "run", download)
    selected = SCENARIO + ",net8-console-app-rebuild-mt-dotnet"
    manifest = preparation.acquire_assets(tmp_path, selected, "test-feed-token")
    definition = ASSET_DEFINITIONS["net8-console-app"]
    assert len(calls) == 1
    command = calls[0]
    assert command[command.index("--name") + 1] == definition["package"]
    assert command[command.index("--version") + 1] == definition["version"]
    assert command[command.index("--feed") + 1] == "MSBuild.TestAssets"
    entries = json.loads(manifest.read_text())["assets"]
    entry = entries["net8-console-app"]
    assert entry["version"] == definition["version"]
    assert sha512(tmp_path / entry["path"]) == entry["sha512"]
    assert "test-feed-token" not in manifest.read_text()


def test_default_asset_acquisition_does_not_download_aspire(tmp_path, monkeypatch):
    monkeypatch.setattr(preparation.shutil, "which", lambda _: "az")
    packages = []

    def download(command, **kwargs):
        packages.append(command[command.index("--name") + 1])
        destination = Path(command[command.index("--path") + 1])
        (destination / "workload.zip").write_bytes(b"workload")

    monkeypatch.setattr(subprocess, "run", download)
    manifest = preparation.acquire_assets(tmp_path, "", "test-feed-token")
    assert len(packages) == len(set(packages)) == 11
    assert "aspire" not in packages
    assert "aspire" not in json.loads(manifest.read_text())["assets"]


@pytest.mark.parametrize("failure", ["download", "missing", "ambiguous"])
def test_failed_asset_acquisition_does_not_publish_a_manifest(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(preparation.shutil, "which", lambda _: "az")

    def download(command, **kwargs):
        if failure == "download":
            raise subprocess.CalledProcessError(1, command)
        if failure == "ambiguous":
            destination = Path(command[command.index("--path") + 1])
            (destination / "one.zip").write_bytes(b"one")
            (destination / "two.zip").write_bytes(b"two")

    monkeypatch.setattr(subprocess, "run", download)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        preparation.acquire_assets(tmp_path, SCENARIO, "test-feed-token")
    assert not (tmp_path / "assets.json").exists()


@pytest.mark.parametrize("include_linux", [False, True])
@pytest.mark.parametrize("override", ["", VERSION])
def test_sdk_acquisition_resolves_once_and_pins_both_platforms(tmp_path, monkeypatch, include_linux, override):
    calls = []

    def install(**kwargs):
        calls.append(kwargs)
        (Path(kwargs["install_dir"]) / "sdk" / VERSION).mkdir(parents=True)
        Path(kwargs["archive_path"]).write_bytes(b"windows archive")

    monkeypatch.setattr(dotnet, "install", install)
    linux = []

    def download(installer, version, destination):
        linux.append((installer, version))
        destination.write_bytes(b"linux archive")

    monkeypatch.setattr(preparation, "download_linux_sdk", download)
    inputs = preparation.acquire_sdks(tmp_path, include_linux, override)
    assert len(calls) == 1
    assert calls[0]["channels"] == ([] if override else ["main"])
    assert calls[0]["versions"] == ([override] if override else [])
    assert inputs["version"] == VERSION
    assert set(inputs["sdks"]) == ({"windows", "linux"} if include_linux else {"windows"})
    assert [version for _, version in linux] == ([VERSION] if include_linux else [])
    for entry in inputs["sdks"].values():
        assert sha512(tmp_path / entry["path"]) == entry["sha512"]


def test_linux_sdk_uses_exact_installer_version_and_primary_feed_fallback(tmp_path, monkeypatch):
    output = "\n".join(
        f"dotnet-install: URL #{index} - primary: {feed}/Sdk/{VERSION}/dotnet-sdk-{VERSION}-win-x64.tar.gz"
        for index, feed in enumerate(("https://builds.dotnet.microsoft.com/dotnet", "https://ci.dot.net/public"))
    )
    commands = []

    def dry_run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(stdout=output)

    monkeypatch.setattr(subprocess, "run", dry_run)
    urls = []

    class Response(io.BytesIO):
        def geturl(self):
            return urls[-1]

    def download(url, **kwargs):
        urls.append(url)
        if len(urls) == 1:
            raise urllib.error.HTTPError(url, 404, "Not found", {}, None)
        return Response(b"linux archive")

    monkeypatch.setattr(preparation.urllib.request, "urlopen", download)
    destination = tmp_path / "linux.tar.gz"
    preparation.download_linux_sdk(tmp_path / "dotnet-install.ps1", VERSION, destination)
    assert commands[0][commands[0].index("-Version") + 1] == VERSION
    assert "-DryRun" in commands[0]
    assert len(urls) == 2 and urls[-1].startswith("https://ci.dot.net/public/")
    assert all(url.endswith(f"/dotnet-sdk-{VERSION}-linux-x64.tar.gz") for url in urls)
    assert destination.read_bytes() == b"linux archive"


def test_linux_sdk_does_not_silently_fall_back_on_authorization_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        stdout=f"primary: https://ci.dot.net/public/Sdk/{VERSION}/dotnet-sdk-{VERSION}-win-x64.tar.gz"))
    download = Mock(side_effect=urllib.error.HTTPError("url", 403, "Forbidden", {}, None))
    monkeypatch.setattr(preparation.urllib.request, "urlopen", download)
    with pytest.raises(urllib.error.HTTPError):
        preparation.download_linux_sdk(tmp_path / "installer.ps1", VERSION, tmp_path / "linux.tar.gz")
    download.assert_called_once()


@pytest.mark.parametrize("retain_archive", [False, True])
def test_existing_sdk_install_optionally_retains_one_selected_archive(tmp_path, monkeypatch, retain_archive):
    class Script(io.BytesIO):
        def info(self):
            return {"Content-Type": "text/plain"}

    monkeypatch.setattr(dotnet, "platform", "win32")
    monkeypatch.setattr(dotnet, "urlopen", lambda _: Script(b"# official installer"))
    monkeypatch.setattr(dotnet, "setup_dotnet", lambda _: None)
    command = Mock()
    monkeypatch.setattr(dotnet, "RunCommand", command)
    archive = tmp_path / "sdk.archive"
    dotnet.install(
        "x64", ["main"], [], False, install_dir=str(tmp_path),
        archive_path=str(archive) if retain_archive else None)
    arguments = command.call_args.args[0]
    if retain_archive:
        assert "-KeepZip" in arguments
        assert arguments[arguments.index("-ZipPath") + 1] == str(archive)
    else:
        assert "-KeepZip" not in arguments and "-ZipPath" not in arguments
    assert arguments[arguments.index("-Channel") + 1] == ChannelMap.get_branch("main")


def test_main_keeps_feed_token_out_of_sdk_installer_and_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("MSBUILD_ASSET_ACCESS_TOKEN", "test-feed-token")
    output = tmp_path / "acquired"
    monkeypatch.setattr("sys.argv", [
        "prepare_msbuild_inputs.py", "--output-directory", str(output), "--include-linux"])
    assets = Mock()
    monkeypatch.setattr(preparation, "acquire_assets", assets)

    def sdks(*args):
        assert "MSBUILD_ASSET_ACCESS_TOKEN" not in preparation.os.environ
        return {"version": VERSION, "sdks": {}}

    monkeypatch.setattr(preparation, "acquire_sdks", sdks)
    preparation.main()
    assert assets.call_args.args[2] == "test-feed-token"
    assert json.loads((output / "inputs.json").read_text())["version"] == VERSION
    assert "test-feed-token" not in (output / "inputs.json").read_text()


def test_pipeline_automates_inputs_without_manual_url_parameters():
    root = Path(__file__).resolve().parents[2]
    pipeline = (root / "eng/pipelines/msbuild-perf.yml").read_text()
    for retired in ("baseSdkUrl", "baseSdkSha512", "linuxSdkUrl", "linuxSdkSha512",
                    "assetManifestUrl", "assetManifestSha512"):
        assert retired not in pipeline
    assert "prepare_msbuild_inputs.py" in pipeline
    assert "MSBUILD_ASSET_ACCESS_TOKEN: $(MSBuildAssetAccessToken)" in pipeline
    assert "stepName: getMSBuildAssetAccessToken" in pipeline
    assert "--asset-manifest (Join-Path $acquired 'assets.json')" in pipeline
    assert "--sdk-sha512 $inputs.sdks.linux.sha512" in pipeline
    assert "default: true" in pipeline
    assert "schedules:" not in pipeline


def test_msbuild_launcher_uses_source_checkout_and_restores_working_directory():
    root = Path(__file__).resolve().parents[2]
    pipeline = (root / "eng/pipelines/msbuild-perf.yml").read_text()
    assert """        Remove-Item Env:\\MSBUILD_SOURCE_ACCESS_TOKEN
        Push-Location $source
        try {
          & "$source\\build.cmd" -configuration Release -pack -ci -msbuildEngine dotnet
          if ($LASTEXITCODE -ne 0) { throw 'MSBuild Release build/pack failed.' }
        } finally { Pop-Location }
""" in pipeline
