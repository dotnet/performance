"""Acquire one channel SDK release and catalog-pinned PerfStar packages for composition."""

import argparse
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from logging import getLogger
from pathlib import Path

import dotnet
from compose_msbuild_sdk import sha512
from msbuild_catalog import ASSET_DEFINITIONS, select_scenarios
from performance.logger import setup_loggers


def acquire_assets(output: Path, scenarios: str, token: str) -> Path:
    if not token:
        raise ValueError("Map a DevDiv feed-authorized token to MSBUILD_ASSET_ACCESS_TOKEN.")
    az = shutil.which("az")
    if not az:
        raise FileNotFoundError("Azure CLI with the azure-devops extension is required.")
    assets = sorted({item["asset"] for item in select_scenarios(scenarios)})
    environment = os.environ.copy()
    environment["AZURE_DEVOPS_EXT_PAT"] = token
    environment["AZURE_DEVOPS_EXT_INTERACTIVE"] = "false"
    entries = {}
    for name in assets:
        definition = ASSET_DEFINITIONS[name]
        destination = output / "packages" / name
        destination.mkdir(parents=True, exist_ok=False)
        getLogger().info("Downloading %s %s from DevDiv/MSBuild.TestAssets",
                        definition["package"], definition["version"])
        subprocess.run([
            az, "artifacts", "universal", "download",
            "--organization", "https://dev.azure.com/devdiv",
            "--project", "DevDiv", "--scope", "project", "--feed", "MSBuild.TestAssets",
            "--name", definition["package"], "--version", definition["version"],
            "--path", str(destination), "--only-show-errors",
        ], check=True, env=environment, timeout=600)
        archives = list(destination.glob("*.zip"))
        if len(archives) != 1:
            raise ValueError(f"{name} must contain exactly one workload ZIP; found {len(archives)}.")
        entries[name] = {
            "version": definition["version"],
            "path": str(archives[0].relative_to(output)),
            "sha512": sha512(archives[0]),
        }
    manifest = output / "assets.json"
    manifest.write_text(json.dumps({"assets": entries}, indent=2) + "\n", encoding="utf-8")
    return manifest


def download_linux_sdk(installer: Path, version: str, destination: Path) -> None:
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
        "-Version", version, "-Architecture", "x64", "-DryRun", "-NoPath",
    ], check=True, capture_output=True, text=True, timeout=120)
    urls = re.findall(r"primary:\s+(https://\S+)", result.stdout)
    if not urls:
        raise ValueError("The SDK installer did not resolve any primary SDK archive URLs.")
    for index, windows_url in enumerate(urls):
        parsed = urllib.parse.urlsplit(windows_url)
        expected = f"dotnet-sdk-{version}-win-x64"
        if (parsed.scheme != "https"
                or parsed.hostname not in ("builds.dotnet.microsoft.com", "ci.dot.net")
                or not parsed.path.rsplit("/", 1)[-1].startswith(expected + ".")
                or parsed.query or parsed.fragment):
            raise ValueError("Unexpected SDK installer archive URL.")
        url = urllib.parse.urlunsplit(parsed._replace(
            path=parsed.path.rsplit("/", 1)[0] + f"/dotnet-sdk-{version}-linux-x64.tar.gz"))
        getLogger().info("Downloading matching Linux SDK %s from %s", version, parsed.hostname)
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                redirected = urllib.parse.urlsplit(response.geturl())
                if redirected.scheme != "https":
                    raise ValueError("SDK download redirected to a non-HTTPS URL.")
                with destination.open("wb") as stream:
                    shutil.copyfileobj(response, stream)
            return
        except urllib.error.HTTPError as error:
            if error.code != 404 or index == len(urls) - 1:
                raise
            getLogger().info("SDK release not on this feed; trying the installer's next primary feed.")
    raise ValueError(f"No matching Linux SDK archive found for {version}.")


def acquire_sdks(output: Path, include_linux: bool, version: str = "") -> dict:
    install = output / "sdk-install"
    archive = output / "windows-sdk.archive"
    dotnet.install(
        architecture="x64", channels=[] if version else ["main"],
        versions=[version] if version else [], verbose=True,
        install_dir=str(install), archive_path=str(archive))
    versions = [path.name for path in (install / "sdk").iterdir() if path.is_dir()]
    if len(versions) != 1:
        raise ValueError("SDK acquisition must resolve exactly one SDK version.")
    resolved = versions[0]
    if version and resolved != version:
        raise ValueError("The installer did not acquire the requested SDK version.")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", resolved):
        raise ValueError("The installer produced an invalid SDK version.")
    getLogger().info("Resolved main SDK: %s", resolved)
    sdks = {"windows": {"path": archive.name, "sha512": sha512(archive)}}
    if include_linux:
        linux = output / "linux-sdk.tar.gz"
        download_linux_sdk(install / "dotnet-install.ps1", resolved, linux)
        sdks["linux"] = {"path": linux.name, "sha512": sha512(linux)}
    return {"version": resolved, "sdks": sdks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-directory", required=True)
    parser.add_argument("--include-linux", action="store_true")
    parser.add_argument("--sdk-version", default="", help="Optional exact version; default: latest main channel")
    parser.add_argument("--scenarios", default="")
    args = parser.parse_args()
    setup_loggers(True)
    token = os.environ.pop("MSBUILD_ASSET_ACCESS_TOKEN", "")
    output = Path(args.output_directory).resolve()
    output.mkdir(parents=True, exist_ok=False)
    acquire_assets(output, args.scenarios, token)
    acquired = acquire_sdks(output, args.include_linux, args.sdk_version.strip())
    (output / "inputs.json").write_text(json.dumps(acquired, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
