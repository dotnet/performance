from logging import getLogger
import re
from dataclasses import dataclass, field
from datetime import timedelta
from glob import glob
import hashlib
import json
import os
import shutil
from subprocess import CalledProcessError, check_output
import sys
import tempfile
import time
from traceback import format_exc
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Optional

from build_runtime_payload import *
import ci_setup
import dotnet
from channel_map import ChannelMap
from dotnet import get_framework_version
from performance.common import RunCommand, retry_on_exception, set_environment_variable
from performance.logger import setup_loggers
from send_to_helix import PerfSendToHelixArgs, perf_send_to_helix

DEFAULT_BUILD_CONFIG = "Release"
APT_LOCK_TIMEOUT_OPTION = "-o DPkg::Lock::Timeout=120"
WASM_NODE_MIN_VERSION = (24, 22, 1)
TARGETING_PACK_COMPONENTS = {
    "Microsoft.NETCore.App.Ref": "runtime",
    "Microsoft.AspNetCore.App.Ref": "aspnetcore-runtime",
    "Microsoft.WindowsDesktop.App.Ref": "windowsdesktop",
}
PUBLIC_TARGETING_PACK_SOURCE = "https://pkgs.dev.azure.com/dnceng/public/_packaging/dotnet-public/nuget/v3/index.json"


def apt_command(arguments: str, *, executable: str = "apt-get") -> str:
    return f"sudo {executable} {APT_LOCK_TIMEOUT_OPTION} {arguments}"


def normalize_wasm_workload_source(source: Optional[str]) -> Optional[str]:
    normalized_source = source.strip() if source else ""
    return normalized_source or None


def set_shell_environment_variable(
        os_group: str,
        name: str,
        value: str) -> str:
    if os_group == "windows":
        return f'set "{name}={value}"'
    return f"export {name}={value}"


def output_counters_for_crank(reports: list[Any]):
    print("#StartJobStatistics")

    statistics: dict[str, list[Any]] = {
        "metadata": [],
        "measurements": []
    }

    for report in reports:
        for test in report["tests"]:
            for counter in test["counters"]:
                measurement_name = f"benchmarkdotnet/{test['name']}/{counter['name']}"
                for result in counter["results"]:
                    statistics["measurements"].append({
                        "name": measurement_name,
                        "value": result
                    })

                if counter["topCounter"] == True:
                    statistics["metadata"].append({
                        "source": "BenchmarkDotNet",
                        "name": measurement_name,
                        "aggregate": "avg",
                        "reduce": "avg",
                        "format": "n0",
                        "shortDescription": f"{test['name']} ({counter['metricName']})"
                    })

    statistics["metadata"] = sorted(statistics["metadata"], key=lambda m: m["name"])

    print(json.dumps(statistics))

    print("#EndJobStatistics")

@dataclass
class RunPerformanceJobArgs:
    run_kind: str
    architecture: str
    os_group: str
    os_distro: Optional[str] = None
    
    logical_machine: Optional[str] = None
    queue: Optional[str] = None
    machine_pool: Optional[str] = None
    framework: Optional[str] = None
    performance_repo_dir: str = "."
    runtime_repo_dir: Optional[str] = None
    core_root_dir: Optional[str] = None
    baseline_core_root_dir: Optional[str] = None
    mono_dotnet_dir: Optional[str] = None
    libraries_download_dir: Optional[str] = None
    versions_props_path: Optional[str] = None
    browser_versions_props_path: Optional[str] = None
    built_app_dir: Optional[str] = None
    extra_bdn_args: Optional[str] = None
    run_categories: str = 'Libraries Runtime'
    helix_access_token: Optional[str] = os.environ.get("HelixAccessToken")
    os_sub_group: Optional[str] = None
    project_file: Optional[str] = None
    partition_count: Optional[int] = None
    build_repository_name: str = os.environ.get("BUILD_REPOSITORY_NAME", "dotnet/performance")
    build_source_branch: str = os.environ.get("BUILD_SOURCEBRANCH", "main")
    build_number: str = os.environ.get("BUILD_BUILDNUMBER", "local")
    build_definition_name: Optional[str] = os.environ.get("BUILD_DEFINITIONNAME")
    build_reason: Optional[str] = os.environ.get("BUILD_REASON")
    internal: bool = False
    pgo_run_type: Optional[str] = None
    physical_promotion_run_type: Optional[str] = None
    r2r_run_type: Optional[str] = None
    experiment_name: Optional[str] = None
    codegen_type: str = "JIT"
    linking_type: str = "dynamic"
    runtime_type: str = "coreclr"
    affinity: Optional[str] = "0"
    run_env_vars: dict[str, str] = field(default_factory=dict[str, str])
    is_scenario: bool = False
    runtime_flavor: Optional[str] = None
    local_build: bool = False
    compare: bool = False
    only_sanity_check: bool = False
    ios_strip_symbols: bool = False
    javascript_engine: str = "NoJS"
    send_to_helix: bool = False
    channel: Optional[str] = None
    perf_repo_hash: Optional[str] = os.environ.get("BUILD_SOURCEVERSION")
    performance_repo_ci: bool = False
    use_local_commit_time: bool = False
    javascript_engine_path: Optional[str] = None
    maui_version: Optional[str] = None
    pdn_path: Optional[str] = None
    os_version: Optional[str] = None
    dotnet_version_link: Optional[str] = None
    wasm_workload_source: Optional[str] = None
    target_csproj: Optional[str] = None
    build_config: str = DEFAULT_BUILD_CONFIG
    live_libraries_build_config: Optional[str] = None
    cross_build: bool = False
    msbuild_scenario_inputs: Optional[str] = None
    msbuild_collect_linux: bool = False
    msbuild_scenarios: str = ""
    msbuild_iterations: Optional[int] = None

# Subdirectory (inside the Helix correlation payload) that holds the pre-downloaded ML.NET resources.
# On the Helix machine this is referenced as <HELIX_CORRELATION_PAYLOAD>/mlnet-resources.
MLNET_RESOURCES_PAYLOAD_SUBDIR = "mlnet-resources"

# Known-good SHA256 of the SSWE word-embedding model (sentiment.emd, 73,674,434 bytes). The asset is
# a fixed pretrained model and is not expected to change; validating the hash guarantees we shipped a
# complete, uncorrupted file (a truncated or proxy-mangled response won't match). If the upstream
# asset is ever intentionally updated, recompute and update this value.
MLNET_SSWE_MODEL_SHA256 = "a8062ef5d3a1ffc079a2b3c439a5533279f4ac6d85882ca8488fb8ff239fefdd"

def try_provision_mlnet_resources(payload_dir: str) -> bool:
    """
    Pre-download the ML.NET SSWE word-embedding model into the correlation payload.

    StochasticDualCoordinateAscentClassifierBench.TrainSentiment applies a pretrained word embedding
    ('sentiment.emd', ~70 MB) that ML.NET otherwise downloads from https://aka.ms/mlnet-resources at
    benchmark runtime. That download stalls on the Helix machines and hangs the whole mlnet work item
    until it times out. Downloading it here on the build agent (reliable connectivity) and pointing
    MICROSOFTML_RESOURCE_PATH at <payload>/mlnet-resources lets ML.NET load it from disk instead.
    ML.NET resolves the model at <MICROSOFTML_RESOURCE_PATH>/Text/Sswe/sentiment.emd.

    Best-effort: returns False on failure so the caller skips the env var and the previous
    (runtime-download) behavior is left unchanged.
    """
    resource_root = os.path.join(payload_dir, MLNET_RESOURCES_PAYLOAD_SUBDIR)
    dest = os.path.join(resource_root, "Text", "Sswe", "sentiment.emd")
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    # The direct blob URL is the redirect target of the aka.ms link; prefer it to avoid the redirect,
    # and fall back to the aka.ms link in case the blob path ever changes.
    urls = [
        "https://mlpublicassets.blob.core.windows.net/assets/Text/Sswe/sentiment.emd",
        "https://aka.ms/mlnet-resources/Text/Sswe/sentiment.emd",
    ]

    last_error: Optional[Exception] = None
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        for url in urls:
            tmp_dest = dest + ".tmp"
            try:
                getLogger().info(f"Downloading ML.NET SSWE model from {url} (attempt {attempt})")
                with urllib.request.urlopen(url, timeout=60) as response:
                    with open(tmp_dest, "wb") as f:
                        shutil.copyfileobj(response, f)

                # The model is a fixed asset, so verify the exact hash to reject any truncated or
                # corrupted download before it can be shipped in the payload.
                sha256 = hashlib.sha256()
                with open(tmp_dest, "rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        sha256.update(chunk)
                actual_hash = sha256.hexdigest()
                if actual_hash != MLNET_SSWE_MODEL_SHA256:
                    raise Exception(f"sha256 {actual_hash} does not match expected {MLNET_SSWE_MODEL_SHA256}")

                os.replace(tmp_dest, dest)
                getLogger().info(f"Downloaded and verified ML.NET SSWE model to {dest}")
                return True
            except Exception as e:
                last_error = e
                getLogger().warning(f"Failed to download ML.NET SSWE model from {url}: {e}")
                if os.path.exists(tmp_dest):
                    os.remove(tmp_dest)
        # Only wait between attempts, not after the final one.
        if attempt < max_attempts:
            time.sleep(10)

    getLogger().warning(
        "Could not pre-provision the ML.NET SSWE model into the payload after retries "
        f"(last error: {last_error}); ML.NET will attempt to download it at benchmark runtime.")
    return False


def get_released_targeting_pack_versions(
        target_framework: str,
        package_names: set[str]) -> dict[str, str]:
    channel = target_framework.removeprefix("net")
    url = f"https://builds.dotnet.microsoft.com/dotnet/release-metadata/{channel}/releases.json"

    def read_metadata():
        with urllib.request.urlopen(url, timeout=60) as response:
            return json.load(response)

    metadata = retry_on_exception(
        read_metadata,
        retry_exceptions=[urllib.error.URLError, TimeoutError])
    if not isinstance(metadata, dict) or metadata.get("channel-version") != channel:
        raise ValueError(f"Invalid public release metadata for {target_framework}: {url}")
    if metadata.get("support-phase") in ("preview", "go-live"):
        getLogger().info(
            "No public GA release for %s; retaining the SDK's targeting packs",
            target_framework)
        return {}

    versions: dict[str, str] = {}
    for package_name in sorted(package_names):
        component = TARGETING_PACK_COMPONENTS[package_name]
        candidates = [
            version
            for release in metadata["releases"]
            if isinstance(component_release := release.get(component), dict)
            and isinstance(version := component_release.get("version"), str)
            and re.fullmatch(rf"{re.escape(channel)}\.\d+", version)
        ]
        if not candidates:
            raise ValueError(
                f"No publicly released {package_name} version for {target_framework}")
        versions[package_name] = max(
            candidates, key=lambda version: tuple(map(int, version.split("."))))
        getLogger().info(
            "Public targeting pack for %s: %s %s",
            target_framework, package_name, versions[package_name])
    return versions


def get_daily_sdk_build_feed(dotnet_root: str) -> Optional[str]:
    '''
    Daily servicing SDKs bundle stable runtime versions (e.g. 11.0.1) whose packs are only
    published to the VMR build's isolated feed. Arcade names that feed after the first eight
    characters of the VMR commit, which the SDK records on the first line of its .version file.
    '''
    dotnet_executable = os.path.join(
        dotnet_root, "dotnet.exe" if sys.platform == "win32" else "dotnet")
    sdk_path = dotnet.get_base_path(dotnet_executable)
    bundled_version = ET.parse(os.path.join(
        sdk_path, "Microsoft.NETCoreSdk.BundledVersions.props")).findtext(
            ".//BundledNETCoreAppPackageVersion")
    if not re.fullmatch(r"\d+\.\d+\.\d+", bundled_version or ""):
        return None
    with open(os.path.join(sdk_path, ".version"), encoding="utf-8") as version_file:
        commit = version_file.readline().strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        getLogger().warning("SDK %s does not record a VMR commit; no build feed added", sdk_path)
        return None

    feed = ("https://pkgs.dev.azure.com/dnceng/public/_packaging/"
            f"darc-pub-dotnet-dotnet-{commit[:8].lower()}/nuget/v3/index.json")
    package_index = feed.replace(
        "/index.json", "/flat2/microsoft.netcore.app.runtime.linux-x64/index.json")
    try:
        with urllib.request.urlopen(package_index, timeout=60) as response:
            versions = json.load(response).get("versions", [])
    except (urllib.error.URLError, TimeoutError, ValueError) as ex:
        # Released SDKs come from internal builds without a public isolated feed.
        getLogger().info("No public build feed for SDK commit %s (%s)", commit, ex)
        return None
    if bundled_version not in versions:
        getLogger().info(
            "Build feed %s does not contain runtime %s; no build feed added", feed, bundled_version)
        return None
    getLogger().info("SDK bundles runtime %s from build feed %s", bundled_version, feed)
    return feed


def add_package_source(nuget_config_path: str, key: str, url: str) -> None:
    with open(nuget_config_path, encoding="utf-8") as config_file:
        config = config_file.read()
    if f'value="{url}"' in config:
        return
    config, replacements = re.subn(
        r"(<packageSources>\s*<clear\s*/>)",
        rf'\1\n    <add key="{key}" value="{url}" />', config, count=1)
    if replacements != 1:
        raise ValueError(f"Cannot add package source {key} to {nuget_config_path}")
    with open(nuget_config_path, "w", encoding="utf-8") as config_file:
        config_file.write(config)


def provision_downlevel_targeting_packs(
        performance_payload_dir: str,
        dotnet_root: str,
        framework: str,
        os_group: str) -> None:
    dotnet_executable = os.path.join(
        dotnet_root, "dotnet.exe" if sys.platform == "win32" else "dotnet")
    sdk_path = dotnet.get_base_path(dotnet_executable)
    sdk_version = os.path.basename(os.path.normpath(sdk_path))
    sdk_match = re.match(r"^(\d+)\.(\d+)\.", sdk_version)
    if not sdk_match:
        raise ValueError(f"Cannot determine the SDK target framework from {sdk_version}")
    sdk_framework_version = tuple(map(int, sdk_match.groups()))

    harness_project = os.path.join(
        performance_payload_dir, "src", "harness", "BenchmarkDotNet.Extensions",
        "BenchmarkDotNet.Extensions.csproj")
    harness_framework = ET.parse(harness_project).findtext(".//TargetFramework")
    if not harness_framework:
        raise ValueError(f"Cannot determine the harness target framework from {harness_project}")
    frameworks = {dotnet.get_target_framework_moniker(framework), harness_framework}
    downlevel_frameworks: list[str] = []
    for target_framework in frameworks:
        match = re.fullmatch(r"net(\d+)\.(\d+)", target_framework)
        if not match:
            raise ValueError(f"Unsupported benchmark target framework: {target_framework}")
        if tuple(map(int, match.groups())) < sdk_framework_version:
            downlevel_frameworks.append(target_framework)
    if not downlevel_frameworks:
        return

    bundled_versions = ET.parse(os.path.join(
        sdk_path, "Microsoft.NETCoreSdk.BundledVersions.props"))
    released_packs: dict[str, dict[str, str]] = {}
    for target_framework in sorted(downlevel_frameworks):
        package_names = {
            package_name
            for reference in bundled_versions.iter("KnownFrameworkReference")
            if reference.get("TargetFramework") == target_framework
            and (package_name := reference.get("TargetingPackName")) is not None
            and package_name in TARGETING_PACK_COMPONENTS
        }
        if "Microsoft.NETCore.App.Ref" not in package_names:
            raise ValueError(
                f"SDK {sdk_version} has no targeting packs for {target_framework}")
        if os_group != "windows":
            package_names.discard("Microsoft.WindowsDesktop.App.Ref")
        versions = get_released_targeting_pack_versions(target_framework, package_names)
        if versions:
            released_packs[target_framework] = versions
    if not released_packs:
        return

    props_path = os.path.join(
        performance_payload_dir, "eng", "DownlevelTargetingPacks.props")
    overrides = ET.Element("Project")
    references = ET.SubElement(ET.SubElement(overrides, "ItemGroup"),
                               "KnownFrameworkReference",
                               {"Update": "@(KnownFrameworkReference)"})
    missing_packs: list[tuple[str, str, str, str]] = []
    for target_framework, packages in released_packs.items():
        for package_name, version in packages.items():
            condition = (
                f"'%(KnownFrameworkReference.TargetFramework)' == '{target_framework}' and "
                f"'%(KnownFrameworkReference.TargetingPackName)' == '{package_name}'")
            ET.SubElement(references, "TargetingPackVersion",
                          {"Condition": condition}).text = version
            installed_pack = os.path.join(dotnet_root, "packs", package_name, version)
            if not os.path.isdir(os.path.join(installed_pack, "ref", target_framework)):
                missing_packs.append((target_framework, package_name, version, installed_pack))

    with tempfile.TemporaryDirectory(prefix="perflab-downlevel-packs-") as temp_dir:
        with open(os.path.join(temp_dir, "global.json"), "w", encoding="utf-8") as global_json:
            json.dump({"sdk": {
                "version": sdk_version, "rollForward": "disable", "allowPrerelease": True
            }}, global_json)

        project = ET.Element("Project", {"Sdk": "Microsoft.NET.Sdk"})
        properties = ET.SubElement(project, "PropertyGroup")
        # The acquisition project must not implicitly restore an unpublished downlevel pack.
        ET.SubElement(properties, "TargetFramework").text = (
            f"net{sdk_match.group(1)}.{sdk_match.group(2)}")
        ET.SubElement(properties, "DisableTransitiveFrameworkReferenceDownloads").text = "true"
        ET.SubElement(project, "Import", {
            "Project": props_path, "Condition": f"Exists('{props_path}')"})
        downloads = ET.SubElement(project, "ItemGroup")
        package_versions: dict[str, set[str]] = {}
        for _, package_name, version, _ in missing_packs:
            package_versions.setdefault(package_name, set()).add(version)
        for package_name, versions_to_download in package_versions.items():
            ET.SubElement(downloads, "PackageDownload", {
                "Include": package_name,
                "Version": ";".join(
                    f"[{version}]" for version in sorted(versions_to_download))})
        project_path = os.path.join(temp_dir, "DownlevelTargetingPacks.csproj")
        ET.ElementTree(project).write(project_path, encoding="utf-8", xml_declaration=True)

        if missing_packs:
            config = ET.Element("configuration")
            sources = ET.SubElement(config, "packageSources")
            ET.SubElement(sources, "clear")
            ET.SubElement(sources, "add", {
                "key": "dotnet-public", "value": PUBLIC_TARGETING_PACK_SOURCE})
            config_path = os.path.join(temp_dir, "NuGet.config")
            ET.ElementTree(config).write(config_path, encoding="utf-8", xml_declaration=True)
            package_root = os.path.join(temp_dir, "packages")
            RunCommand([
                dotnet_executable, "restore", project_path,
                "--configfile", config_path, "--packages", package_root,
            ], verbose=True, retry=1).run(temp_dir)
            for target_framework, package_name, version, installed_pack in missing_packs:
                restored_pack = os.path.join(
                    package_root, package_name.lower(), version)
                if not os.path.isdir(os.path.join(restored_pack, "ref", target_framework)):
                    raise ValueError(f"NuGet did not restore {package_name} {version}")
                shutil.copytree(restored_pack, installed_pack, dirs_exist_ok=True)

        os.makedirs(os.path.dirname(props_path), exist_ok=True)
        ET.indent(overrides, space="  ")
        ET.ElementTree(overrides).write(props_path, encoding="utf-8", xml_declaration=True)

        for target_framework, packages in released_packs.items():
            try:
                output = check_output([
                    dotnet_executable, "msbuild", project_path, "-nologo",
                    "-t:ProcessFrameworkReferences", f"-p:TargetFramework={target_framework}",
                    f"-p:EnableWindowsTargeting={'true' if os_group == 'windows' else 'false'}",
                    "-getItem:TargetingPack",
                ], cwd=temp_dir, text=True)
            except CalledProcessError as error:
                raise ValueError(
                    f"SDK {sdk_version} could not evaluate the {target_framework} "
                    f"targeting-pack overrides:\n{error.output}") from error
            selected_packs = json.loads(output)["Items"]["TargetingPack"]
            for package_name, version in packages.items():
                selections = [
                    item for item in selected_packs
                    if item["NuGetPackageId"] == package_name
                ]
                selected_versions = {item["NuGetPackageVersion"] for item in selections}
                if selected_versions != {version}:
                    raise ValueError(
                        f"SDK {sdk_version} did not honor the {target_framework} "
                        f"{package_name} override: expected {version}, "
                        f"selected {selected_versions}")
                if any(not os.path.isdir(item.get("PackageDirectory", "")) for item in selections):
                    raise ValueError(
                        f"SDK {sdk_version} could not locate staged {package_name} {version}")
                # Worker setup replaces the SDK, so retain the verified packs separately.
                shutil.copytree(
                    os.path.join(dotnet_root, "packs", package_name, version),
                    os.path.join(performance_payload_dir, "eng", "DownlevelTargetingPacks",
                                 package_name, version),
                    dirs_exist_ok=True)
    getLogger().info("Staged public downlevel targeting-pack overrides at %s", props_path)


def get_pre_commands(
        os_group: str,
        os_distro: Optional[str],
        internal: bool,
        runtime_type: str,
        codegen_type: str,
        build_config: str,
        v8_version: str,
        wasm_local_package_version: Optional[str] = None,
        wasm_workload_source: Optional[str] = None,
        wasm_crossgen2_tasks_dir: Optional[str] = None,
        use_legacy_trace: bool = True):
    if os_group == "windows" and runtime_type in ("wasm", "wasm_coreclr"):
        raise ValueError(
            "WASM performance job prerequisite setup is not supported on Windows")

    helix_pre_commands: list[str] = []

    # Remember the previous PYTHONPATH that was set so it can be restored in the post commands
    if os_group == "windows":
        helix_pre_commands += ["set ORIGPYPATH=%PYTHONPATH%"]
    else:
        helix_pre_commands += ["export ORIGPYPATH=$PYTHONPATH"]

    # Create separate list of commands to handle the next part. 
    # On non-Windows, these commands are chained together with && so they will stop if any fail
    install_prerequisites: list[str] = []

    if internal:
        # Run inside a python venv
        if os_group == "windows":
            install_prerequisites += [
                "(py -3 -c \"exit(1 if __import__('sys').version_info[:2] == (3, 13) and 'experimental free-threading' in __import__('sys').version.lower() else 0)\" && py -3 -m venv %HELIX_WORKITEM_ROOT%\\.venv || py -3.13 -m venv %HELIX_WORKITEM_ROOT%\\.venv)",
                "call %HELIX_WORKITEM_ROOT%\\.venv\\Scripts\\activate.bat",
                "echo on" # venv activate script turns echo off, so turn it back on
            ]
        else:
            if os_group != "osx":
                if os_distro == "azurelinux":
                    install_prerequisites += [
                        "sudo tdnf -y install python3-pip"
                    ]
                else:
                    if use_legacy_trace:
                        # https://github.com/dotnet/runtime/pull/101142
                        install_prerequisites += [apt_command("remove -y lttng-modules-dkms")]
                    install_prerequisites += [apt_command("-y install python3-pip")]

            install_prerequisites += [
                "python3 -m venv $HELIX_WORKITEM_ROOT/.venv",
                ". $HELIX_WORKITEM_ROOT/.venv/bin/activate"
            ]

        # Clear the PYTHONPATH first so that modules installed elsewhere are not used
        # Note: On Windows, 'set PYTHONPATH=' must be a separate command, not chained with &&,
        # otherwise Python fails with "OSError: failed to make path absolute"
        if os_group == "windows":
            helix_pre_commands += ["set PYTHONPATH="]
        else:
            install_prerequisites += ["export PYTHONPATH="]

        # Install python pacakges needed to upload results to azure storage
        install_prerequisites += [
            f"python -m pip install -U pip",
            f"python -m pip install cryptography==46.0.3",
            f"python -m pip install azure.storage.blob==12.13.0",
            f"python -m pip install azure.storage.queue==12.4.0",
            f"python -m pip install azure.identity==1.16.1",
            f"python -m pip install urllib3==1.26.19",
            f"python -m pip install opentelemetry-api==1.23.0",
            f"python -m pip install opentelemetry-sdk==1.23.0",
            f"python -m pip install six==1.17.0",
        ]

        # Install prereqs for NodeJS https://github.com/dotnet/runtime/pull/40667 
        # TODO: is this still needed? It seems like it was added to support wasm which is already setting up everything
        if os_group != "windows" and os_group != "osx":
            if os_distro == "azurelinux":
                install_prerequisites += [
                    "sudo tdnf -y install curl ca-certificates"
                ]
            else:
                install_prerequisites += [
                    apt_command("update"),
                    apt_command(
                        "-y install curl dirmngr apt-transport-https lsb-release ca-certificates",
                        executable="apt"
                    )
                ]

    # Set up everything needed for WASM runs (both Mono and CoreCLR)
    if runtime_type in ("wasm", "wasm_coreclr"):
        use_workload_source = (
            runtime_type == "wasm_coreclr" and bool(wasm_workload_source))
        if runtime_type == "wasm_coreclr":
            if wasm_local_package_version:
                install_prerequisites += [
                    set_shell_environment_variable(
                        os_group,
                        "PERFLAB_WASM_PACKAGE_VERSION",
                        wasm_local_package_version)
                ]
                if wasm_crossgen2_tasks_dir:
                    install_prerequisites += [
                        set_shell_environment_variable(
                            os_group,
                            "PERFLAB_WASM_CROSSGEN2_TASKS_DIR",
                            wasm_crossgen2_tasks_dir)
                    ]
            elif not use_workload_source:
                raise ValueError(
                    "CoreCLR WASM requires either a private runtime payload or "
                    "a coherent WASM workload source")

        if os_distro == "azurelinux":
            # Azure Linux uses tdnf package manager
            install_prerequisites += [
                "sudo tdnf -y update",
                "sudo tdnf -y remove nodejs",
                "sudo tdnf -y install ca-certificates curl gnupg nodejs npm",
                f"test -n \"{v8_version}\"",
                "npm install --prefix $HELIX_WORKITEM_ROOT jsvu -g",
                f"$HELIX_WORKITEM_ROOT/bin/jsvu --os=linux64 v8@{v8_version}",
                f"export V8_ENGINE_PATH=~/.jsvu/bin/v8-{v8_version}",
                "${V8_ENGINE_PATH} -e 'console.log(`V8 version: ${this.version()}`)'"
            ]
        else:
            node_major, node_minor, node_patch = WASM_NODE_MIN_VERSION
            node_min_version = ".".join(map(str, WASM_NODE_MIN_VERSION))
            # Use one expression: semicolons delimit Helix's MSBuild pre-command list.
            # Avoid backslashes: the Helix submission rewrites them to '/' on Unix.
            node_version_check = (
                "node -e '(([major, minor, patch]) => "
                f"major === {node_major} && "
                f"(minor > {node_minor} || (minor === {node_minor} && patch >= {node_patch})) && "
                "/^[0-9]+[.][0-9]+[.][0-9]+$/.test(process.versions.node) "
                '? console.log("Node.js " + process.versions.node) '
                f': (console.error("Node.js >= {node_min_version} in the {node_major}.x line is required, found " '
                '+ process.versions.node), process.exit(1)))'
                '(process.versions.node.split(".").map(Number))\''
            )
            install_prerequisites += [
                apt_command("-y remove nodejs"),
                apt_command("update"),
                apt_command("install -y ca-certificates curl gnupg"),
                "sudo mkdir -p /etc/apt/keyrings",
                "sudo rm -f /etc/apt/keyrings/nodesource.gpg",
                "curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | sudo gpg --dearmor --batch -o /etc/apt/keyrings/nodesource.gpg",
                f"export NODE_MAJOR={node_major}",
                "echo \"deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_$NODE_MAJOR.x nodistro main\" | sudo tee /etc/apt/sources.list.d/nodesource.list",
                apt_command("update"),
                apt_command("autoremove -y", executable="apt"),
                apt_command("install nodejs -y"),
                node_version_check,
                f"test -n \"{v8_version}\"",
                "npm install --prefix $HELIX_WORKITEM_ROOT jsvu -g",
                f"$HELIX_WORKITEM_ROOT/bin/jsvu --os=linux64 v8@{v8_version}",
                f"export V8_ENGINE_PATH=~/.jsvu/bin/v8-{v8_version}",
                "${V8_ENGINE_PATH} -e 'console.log(`V8 version: ${this.version()}`)'"
            ]

        if not use_workload_source:
            correlation_payload = (
                "%HELIX_CORRELATION_PAYLOAD%\\built-nugets"
                if os_group == "windows"
                else "$HELIX_CORRELATION_PAYLOAD/built-nugets")
            install_prerequisites.insert(
                0,
                set_shell_environment_variable(
                    os_group,
                    "RestoreAdditionalProjectSources",
                    correlation_payload))

    # Add the install_prerequisites to the pre_commands
    if os_group == "windows":
        # Chain Windows commands with error checking using && to ensure each command succeeds
        # If any command fails, set PERF_PREREQS_INSTALL_FAILED and report the error
        if install_prerequisites:
            combined_prerequisites = " && ".join(install_prerequisites)
            helix_pre_commands += [
                'echo ** Installing prerequisites **',
                f'{combined_prerequisites} || set PERF_PREREQS_INSTALL_FAILED=1',
                'if defined PERF_PREREQS_INSTALL_FAILED (echo ** Error: Failed to install prerequisites ** && exit /b 1)'
            ]
    else:
        if install_prerequisites:
            combined_prerequisites = " && ".join(install_prerequisites)
            helix_pre_commands += [
                'echo "** Installing prerequisites **"',
                f"{combined_prerequisites} || export PERF_PREREQS_INSTALL_FAILED=1",
                'test "x$PERF_PREREQS_INSTALL_FAILED" = "x1" && echo "** Error: Failed to install prerequisites **"',
                # If prereqs failed, check for a non-transient corrupted dpkg/apt state. If found,
                # machine_health takes the machine out of Helix rotation and notifies the perf team.
                # Runs directly from the correlation payload since the venv/PYTHONPATH are not set up
                # yet at this point. Preserve the prerequisite failure after the best-effort check.
                'if [ "x$PERF_PREREQS_INSTALL_FAILED" = "x1" ]; then python3 "$HELIX_CORRELATION_PAYLOAD/performance/scripts/machine_health.py" check || true; exit 1; fi'
            ]

    # Set MONO_ENV_OPTIONS with for Mono Interpreter runs
    if codegen_type.lower() == "interpreter" and runtime_type == "mono":
        if os_group == "windows":
            helix_pre_commands += ['set MONO_ENV_OPTIONS="--interpreter"']
        else:
            helix_pre_commands += ['export MONO_ENV_OPTIONS="--interpreter"']

    # Enable MSBuild node communication logs
    if os_group == "windows":
        helix_pre_commands += ["set MSBUILDDEBUGCOMM=1", 'set "MSBUILDDEBUGPATH=%HELIX_WORKITEM_UPLOAD_ROOT%"']
    else:
        helix_pre_commands += ["export MSBUILDDEBUGCOMM=1", 'export "MSBUILDDEBUGPATH=$HELIX_WORKITEM_UPLOAD_ROOT"']

    # Copy the performance repo and root directory to the work item directory
    if os_group == "windows":
        helix_pre_commands += [ 
            "robocopy /np /nfl /ndl /e %HELIX_CORRELATION_PAYLOAD%\\performance %HELIX_WORKITEM_ROOT%\\performance",
            "robocopy /np /nfl /ndl /e %HELIX_CORRELATION_PAYLOAD%\\root %HELIX_WORKITEM_ROOT%" ]
    else:
        helix_pre_commands += [ 
            "mkdir -p $HELIX_WORKITEM_ROOT/performance && cp -R $HELIX_CORRELATION_PAYLOAD/performance/* $HELIX_WORKITEM_ROOT/performance",
            "cp -R $HELIX_CORRELATION_PAYLOAD/root/* $HELIX_WORKITEM_ROOT" ]

    # invoke the machine-setup
    if os_group == "windows":
        helix_pre_commands += ["call %HELIX_WORKITEM_ROOT%\\machine-setup.cmd"]
    else:
        helix_pre_commands += [
            "chmod +x $HELIX_WORKITEM_ROOT/machine-setup.sh",
            ". $HELIX_WORKITEM_ROOT/machine-setup.sh",
        ]

    # ensure that the PYTHONPATH is set to the scripts directory
    # TODO: Run scripts out of work item directory instead of payload directory
    if os_group == "windows":
        helix_pre_commands += ["set PYTHONPATH=%HELIX_CORRELATION_PAYLOAD%\\scripts%3B%HELIX_CORRELATION_PAYLOAD%"]
    else:
        helix_pre_commands += ["export PYTHONPATH=$HELIX_CORRELATION_PAYLOAD/scripts:$HELIX_CORRELATION_PAYLOAD"]

    # If we are running not release, make sure we make that very clear.
    if build_config.lower() != "release":
        banner = [
            "(echo ======================================================)",
            f"(echo NON-RELEASE BUILD CONFIG: {build_config})",
            "(echo ======================================================)",
        ]

        helix_pre_commands = banner + helix_pre_commands
        
    return helix_pre_commands

def get_post_commands(os_group: str, internal: bool, runtime_type: str):
    if os_group == "windows":
        helix_post_commands = ["set PYTHONPATH=%ORIGPYPATH%"]
    else:
        helix_post_commands = ["export PYTHONPATH=$ORIGPYPATH"]

    if internal:
        if os_group == "windows":
            # Must use 'call' to invoke deactivate.bat, otherwise the batch file
            # transfers control to deactivate.bat and never returns, causing the
            # EXIT /b %_commandExitCode% at the end of the Helix work item to never run
            helix_post_commands += ["call deactivate"]
        else:
            helix_post_commands += ["deactivate"] # deactivate venv

    if runtime_type == "wasm" and os_group != "windows":
        helix_post_commands += [
            """test -d "$HELIX_WORKITEM_UPLOAD_ROOT" && (
                export _PERF_DIR=$HELIX_WORKITEM_ROOT/performance;
                mkdir -p $HELIX_WORKITEM_UPLOAD_ROOT/log;
                find $_PERF_DIR -name '*.binlog' | xargs -I{} cp {} $HELIX_WORKITEM_UPLOAD_ROOT/log;
                test "$_commandExitCode" -eq 0 || (
                    mkdir -p $HELIX_WORKITEM_UPLOAD_ROOT/log/MicroBenchmarks/obj;
                    mkdir -p $HELIX_WORKITEM_UPLOAD_ROOT/log/MicroBenchmarks/bin;
                    mkdir -p $HELIX_WORKITEM_UPLOAD_ROOT/log/BenchmarkDotNet.Autogenerated/obj;
                    mkdir -p $HELIX_WORKITEM_UPLOAD_ROOT/log/for-running;
                    cp -R $_PERF_DIR/artifacts/obj/MicroBenchmarks $HELIX_WORKITEM_UPLOAD_ROOT/log/MicroBenchmarks/obj;
                    cp -R $_PERF_DIR/artifacts/bin/MicroBenchmarks $HELIX_WORKITEM_UPLOAD_ROOT/log/MicroBenchmarks/bin;
                    cp -R $_PERF_DIR/artifacts/obj/BenchmarkDotNet.Autogenerated $HELIX_WORKITEM_UPLOAD_ROOT/log/BenchmarkDotNet.Autogenerated/obj;
                    cp -R $_PERF_DIR/artifacts/bin/for-running $HELIX_WORKITEM_UPLOAD_ROOT/log/for-running))"""]

    return helix_post_commands

def logical_machine_to_queue(logical_machine: str, internal: bool, os_group: str, architecture: str):
    if os_group == "windows":
        if not internal:
            return "Windows.10.Amd64.ClientRS4.DevEx.15.8.Open"
        else:
            queue_map = {
                "perftiger": "Windows.11.Amd64.Tiger.Perf",
                "perftiger_crossgen": "Windows.11.Amd64.Tiger.Perf",
                "perfpixel4a": "Windows.11.Amd64.Pixel.Perf",
                "perfpixel10a": "Windows.11.Amd64.Pixel.10.Perf",
                "perfampere": "Windows.Server.Arm64.Perf",
                "perfviper": "Windows.11.Amd64.Viper.Perf",
                "perfwombat": "Windows.11.Amd64.Wombat.Perf",
                "cloudvm": "Windows.10.Amd64"
            }
            return queue_map.get(logical_machine, "Windows.11.Amd64.Tiger.Perf")
    else:
        if not internal:
            if architecture == "arm64":
                return "ubuntu.1804.armarch.open"
            else:
                return "Ubuntu.2204.Amd64.Open"
        else:
            queue_map = {
                "perfampere": "Ubuntu.2204.Arm64.Perf",
                "perfcobalt": "AzureLinux.3.Cobalt.Arm64.Perf",
                "perfiphone17": "Mac.iPhone.17.Perf",
                "perftiger_crossgen": "Ubuntu.1804.Amd64.Tiger.Perf",
                "perfviper": "Ubuntu.2204.Amd64.Viper.Perf",
                "perfwombat": "AzureLinux.3.Amd64.Wombat.Perf",
                "cloudvm": "Ubuntu.2204.Amd64"
            }
            return queue_map.get(logical_machine, "Ubuntu.2204.Amd64.Tiger.Perf")

def resolve_queue(args: RunPerformanceJobArgs):
    if args.queue is None:
        if args.logical_machine is None:
            raise Exception("Either queue or logical machine must be specifed")
        args.queue = logical_machine_to_queue(args.logical_machine, args.internal, args.os_group, args.architecture)
        if not args.internal:
            # Public/PR runs use the stock open queues (Ubuntu on non-Windows), so the logical machine's distro (e.g. azurelinux) doesn't apply.
            args.os_distro = None if args.os_group == "windows" else "ubuntu"

def get_bdn_arguments(
        run_categories: str,
        internal: bool,
        os_group: str,
        runtime_type: str,
        codegen_type: str,
        only_sanity_check: bool = False,
        affinity: Optional[str] = None,
        experiment_name: Optional[str] = None,
        javascript_engine: Optional[str] = None,
        javascript_engine_path: Optional[str] = None,
        product_version: Optional[str] = None,
        corerun_payload_dir: Optional[str] = None,
        extra_bdn_args: Optional[str] = None,
        framework: Optional[str] = None) -> list[str]:
    bdn_arguments = ["--anyCategories", run_categories]

    if affinity is not None and not "0":
        bdn_arguments += ["--affinity", affinity]

    if not internal:
        bdn_arguments += [
            "--iterationCount", "1", 
            "--warmupCount", "0", 
            "--invocationCount", "1", 
            "--unrollFactor", "1", 
            "--strategy", "ColdStart", 
            "--stopOnFirstError", "true"
        ]

    category_exclusions: list[str] = []

    is_aot = codegen_type.lower() == "aot"
    if runtime_type == "mono":
        # TODO: Validate if this exclusion filter is still needed
        bdn_arguments += ["--exclusion-filter", "*Perf_Image*", "*Perf_NamedPipeStream*"]

        if is_aot:
            category_exclusions += ["NoAOT", "NoWASM"]
            bdn_arguments += [
                "--runtimes", "monoaotllvm",
                "--aotcompilerpath", "$HELIX_CORRELATION_PAYLOAD/monoaot/mono-aot-cross",
                "--customruntimepack", "$HELIX_CORRELATION_PAYLOAD/monoaot/pack", 
                "--aotcompilermode", "llvm",
            ]
        else:
            category_exclusions += ["NoMono"]

        if codegen_type.lower() == "interpreter":
            category_exclusions += ["NoInterpreter"]

    if experiment_name == "memoryRandomization":
        bdn_arguments += ["--memoryRandomization", "true"]

    if runtime_type == "wasm":
        category_exclusions += ["NoInterpreter", "NoWASM", "NoMono"]

        assert javascript_engine_path is not None
        bdn_arguments += [
            "--wasmEngine", javascript_engine_path,
            "--cli", "$HELIX_CORRELATION_PAYLOAD/dotnet/dotnet",
            "--wasmProcessTimeout", "20",
        ]

        if is_aot:
            bdn_arguments += [
                "--aotcompilermode", "wasm",
                "--buildTimeout", "3600"
            ]

    if runtime_type == "wasm_coreclr":
        category_exclusions += ["NoWASM", "NoWasmCoreCLR", "NoMono"]

        assert javascript_engine_path is not None
        bdn_arguments += [
            "--wasmEngine", javascript_engine_path,
            "--cli", "$HELIX_CORRELATION_PAYLOAD/dotnet/dotnet",
            "--buildTimeout", "1200",
            "--wasmProcessTimeout", "20"
        ]

    if runtime_type == "coreclr_r2r_interpreter":
        if framework is None:
            raise ValueError("A target framework is required for the R2R interpreter")
        runtime_version = get_framework_version(framework)
        r2r_runtime = f"r2r{runtime_version.major}_{runtime_version.minor}"
        bdn_arguments += [
            "--msbuild-arguments",
            "/p:PublishReadyToRunCrossgen2ExtraArgs=--target-allows-runtime-code-generation:false",
        ]
        if os_group == "windows":
            bdn_arguments += [
                "--runtimes", r2r_runtime,
                "--customruntimepack", "%HELIX_CORRELATION_PAYLOAD%\\r2r_interpreter\\runtimepack",
                "--aotcompilerpath", "%HELIX_CORRELATION_PAYLOAD%\\r2r_interpreter\\crossgen2",
            ]
        else:
            bdn_arguments += [
                "--runtimes", r2r_runtime,
                "--customruntimepack", "$HELIX_CORRELATION_PAYLOAD/r2r_interpreter/runtimepack",
                "--aotcompilerpath", "$HELIX_CORRELATION_PAYLOAD/r2r_interpreter/crossgen2",
            ]

    if category_exclusions:
        bdn_arguments += ["--category-exclusion-filter", *set(category_exclusions)]

    bdn_arguments += ["--logBuildOutput", "--generateBinLog"]

    if only_sanity_check:
        bdn_arguments += ["--filter", "System.Tests.Perf_*"]

    if runtime_type == "mono" and not is_aot:
        assert product_version is not None
        if os_group == "windows":
            bdn_arguments += ["--corerun", f"%HELIX_CORRELATION_PAYLOAD%\\dotnet-mono\\shared\\Microsoft.NETCore.App\\{product_version}\\corerun.exe"]
        else:
            bdn_arguments += ["--corerun", f"$HELIX_CORRELATION_PAYLOAD/dotnet-mono/shared/Microsoft.NETCore.App/{product_version}/corerun"]

    if corerun_payload_dir is not None:
        if os_group == "windows":
            bdn_arguments += ["--corerun", f"%HELIX_CORRELATION_PAYLOAD%\\{corerun_payload_dir}\\CoreRun.exe"]
        else:
            bdn_arguments += ["--corerun", f"$HELIX_CORRELATION_PAYLOAD/{corerun_payload_dir}/corerun"]

    if extra_bdn_args:
        bdn_arguments += extra_bdn_args.split(" ")

    return bdn_arguments

def get_run_configurations(
        run_kind: str,
        runtime_type: str,
        codegen_type: str,
        pgo_run_type: Optional[str] = None,
        physical_promotion_run_type: Optional[str] = None,
        r2r_run_type: Optional[str] = None,
        experiment_name: Optional[str] = None,
        linking_type: Optional[str] = None,
        runtime_flavor: Optional[str] = None,
        ios_strip_symbols: bool = False,
        javascript_engine: Optional[str] = None,
        build_config: Optional[str] = None):
    
    configurations = { "CompilationMode": "Tiered", "RunKind": run_kind }

    is_aot = codegen_type.lower() == "aot"
    if runtime_type == "mono":
        llvm = is_aot
        configurations["LLVM"] = str(llvm)
        configurations["MonoInterpreter"] = str(codegen_type.lower() == "interpreter")
        configurations["MonoAOT"] = str(is_aot)

    if runtime_type == "wasm":
        configurations["CompilationMode"] = "wasm"
        if is_aot:
            configurations["AOT"] = "true"

        if javascript_engine == "javascriptcore":
            configurations["JSEngine"] = "javascriptcore"

    if runtime_type == "wasm_coreclr":
        configurations["CompilationMode"] = "wasm"
        configurations["RuntimeType"] = str(runtime_flavor)
        if is_aot:
            configurations["AOT"] = "true"

    if pgo_run_type == "nodynamicpgo":
        configurations["PGOType"] = "nodynamicpgo"

    if physical_promotion_run_type == "physicalpromotion":
        configurations["PhysicalPromotionType"] = "physicalpromotion"

    if r2r_run_type == "nor2r":
        configurations["R2RType"] = "nor2r"
    elif r2r_run_type == "r2r":
        configurations["R2RType"] = "r2r"
    elif r2r_run_type == "r2r_composite":
        # CoreCLR WASM composite R2R gets its own PerfLab history, distinct from per-assembly r2r.
        configurations["R2RType"] = "r2r_composite"

    if runtime_type == "coreclr_r2r_interpreter":
        configurations["R2RType"] = "r2r_interpreter"

    if experiment_name is not None:
        configurations["ExperimentName"] = experiment_name

    # dotnet/runtime Android sample app scenarios
    if run_kind == "android_scenarios":
        if runtime_flavor != "coreclr":
            raise ValueError("Runtime Android scenarios only support CoreCLR")
        configurations["CodegenType"] = str(codegen_type)
        configurations["LinkingType"] = str(linking_type)
        configurations["RuntimeType"] = str(runtime_flavor)

    # dotnet/runtime iOS sample app scenarios
    if run_kind == "ios_scenarios":
        if runtime_flavor != "coreclr":
            raise ValueError("Runtime iOS scenarios only support CoreCLR and NativeAOT")
        configurations["CodegenType"] = str(codegen_type)
        configurations["RuntimeType"] = str(runtime_flavor)
        configurations["iOSStripSymbols"] = str(ios_strip_symbols)

    # .NET Android and .NET MAUI Android sample app scenarios
    if run_kind in ["maui_scenarios_android", "maui_scenarios_android_innerloop"]:
        if not runtime_flavor in ("mono", "coreclr"):
            raise Exception(f"Runtime flavor must be specified for {run_kind}")
        configurations["CodegenType"] = str(codegen_type)
        configurations["RuntimeType"] = str(runtime_flavor)
        if build_config is not None and build_config != DEFAULT_BUILD_CONFIG:
            configurations["BuildConfig"] = build_config

    # .NET iOS and .NET MAUI iOS sample app scenarios
    if run_kind == "maui_scenarios_ios":
        if not runtime_flavor in ("mono", "coreclr"):
            raise Exception("Runtime flavor must be specified for maui_scenarios_ios")
        configurations["CodegenType"] = str(codegen_type)
        configurations["RuntimeType"] = str(runtime_flavor)
        if build_config is not None and build_config != DEFAULT_BUILD_CONFIG:
            configurations["BuildConfig"] = build_config

    return configurations

def get_work_item_command(
        os_group: str,
        target_csproj: str,
        architecture: str,
        perf_lab_framework: str,
        internal: bool,
        wasm: bool,
        bdn_artifacts_dir: str,
        wasm_coreclr: bool = False,
        wasm_ready_to_run: bool = False,
        only_sanity_check: bool = False,
        wasm_workload_source: Optional[str] = None,
        wasm_ready_to_run_composite: bool = False):
    if os_group == "windows":
        work_item_command = [
            "python",
            "%HELIX_WORKITEM_ROOT%\\performance\\scripts\\benchmarks_ci.py", 
            "--csproj", f"%HELIX_WORKITEM_ROOT%\\performance\\{target_csproj}"]
    else:
        work_item_command = [
            "python3",
            "$HELIX_WORKITEM_ROOT/performance/scripts/benchmarks_ci.py", 
            "--csproj", f"$HELIX_WORKITEM_ROOT/performance/{target_csproj}"]
        
    work_item_command += [ 
        "--incremental", "no",
        "--architecture", architecture,
        "-f", perf_lab_framework]
    
    if internal:
        work_item_command += ["--upload-to-perflab-container"]

    if perf_lab_framework != "net472":
        if os_group == "windows":
            work_item_command += ["--dotnet-versions", "%DOTNET_VERSION%"]
        else:
            work_item_command += ["--dotnet-versions", "$DOTNET_VERSION"]

    if wasm:
        dotnet_path = (
            "%HELIX_CORRELATION_PAYLOAD%\\dotnet\\"
            if os_group == "windows"
            else "$HELIX_CORRELATION_PAYLOAD/dotnet/")
        work_item_command += [
            "--run-isolated",
            "--wasm",
            "--dotnet-path",
            dotnet_path,
        ]
        if wasm_coreclr:
            work_item_command += ["--wasm-runtime-flavor", "CoreCLR"]
            if wasm_ready_to_run_composite:
                work_item_command += ["--wasm-ready-to-run-composite"]
            elif wasm_ready_to_run:
                work_item_command += ["--wasm-ready-to-run"]
            if (wasm_ready_to_run or wasm_ready_to_run_composite) and wasm_workload_source:
                work_item_command += [
                    "--wasm-workload-source",
                    wasm_workload_source,
                ]

    work_item_command += ["--bdn-artifacts", bdn_artifacts_dir]

    return work_item_command

def get_target_framework(args: RunPerformanceJobArgs, channel: str) -> str:
    if args.framework:
        runtime_version = re.fullmatch(r"(?:net|nativeaot|netcoreapp)(\d+)\.\d+", args.framework)
        if runtime_version and int(runtime_version.group(1)) < 10:
            raise ValueError(
                "Runtime targeting is retired for .NET versions earlier than 10; use a historical performance checkout.")
        return args.framework
    return ChannelMap.get_target_framework_moniker(
        channel, mobile=args.run_kind.startswith("maui_scenarios")
        or args.run_kind in ("android_scenarios", "ios_scenarios")
        or args.runtime_type in ("AndroidCoreCLR", "iOSCoreCLR", "iOSNativeAOT"))


def run_performance_job(args: RunPerformanceJobArgs):
    setup_loggers(verbose=True)

    if args.runtime_type in ("AndroidMono", "iOSMono"):
        raise ValueError(f"{args.runtime_type} performance scenarios are no longer supported")

    branch = os.environ.get("BUILD_SOURCEBRANCH")
    cleaned_branch_name = "main"
    if branch is not None and branch.startswith("refs/heads/release"):
        cleaned_branch_name = branch.replace("refs/heads/", "")
    channel = args.channel or cleaned_branch_name
    args.framework = get_target_framework(args, channel)

    resolve_queue(args)

    if args.performance_repo_ci:
        # needs to be unique to avoid logs overwriting in mc.dot.net
        build_config = f"{args.architecture}_{args.channel}_{args.run_kind}"
        if args.dotnet_version_link is not None:
            build_config = f"{args.architecture}_{args.channel}_Linked_{args.run_kind}"
        helix_type = f"test/performance_{build_config}/"
    else:
        if args.framework is None:
            raise Exception("Framework not configured")
        
        build_config = f"{args.architecture}.{args.run_kind}.{args.framework}"
        helix_type = f"test/performance/{args.run_kind}/{args.framework}/{args.architecture}/"
        if args.runtime_type == "wasm":
            if args.codegen_type.lower() == "aot":
                helix_type += "/wasm/aot"
            else:
                helix_type += "/wasm"

    if not args.send_to_helix:
        # _BuildConfig is used by CI during log publishing
        set_environment_variable("_BuildConfig", build_config, save_to_pipeline=True) 
    
    if args.project_file is None:
        args.project_file = os.path.join(args.performance_repo_dir, "eng", "performance", "helix.proj")
    
    args.performance_repo_dir = os.path.abspath(args.performance_repo_dir)

    if args.target_csproj is None:
        if args.os_group == "windows":
            args.target_csproj="src\\benchmarks\\micro\\MicroBenchmarks.csproj"
        else:
            args.target_csproj="src/benchmarks/micro/MicroBenchmarks.csproj"
    elif args.os_group != "windows":
        args.target_csproj = args.target_csproj.replace("\\", "/")

    if args.libraries_download_dir is None and not args.performance_repo_ci and args.runtime_repo_dir is not None:
        args.libraries_download_dir = os.path.join(args.runtime_repo_dir, "artifacts")
    
    ios_coreclr = args.runtime_type == "iOSCoreCLR"
    ios_nativeaot = args.runtime_type == "iOSNativeAOT"
    is_aot = args.codegen_type.lower() == "aot"
    is_mono = args.runtime_type == "mono"
    mono_aot = is_mono and is_aot
    mono_dotnet = is_mono and not is_aot
    wasm_coreclr = args.runtime_type == "wasm_coreclr"
    wasm = args.runtime_type == "wasm" or wasm_coreclr  # wasm_coreclr also uses wasm infrastructure
    wasm_aot = wasm and is_aot and not wasm_coreclr
    if args.r2r_run_type == "r2r_composite" and not wasm_coreclr:
        raise Exception("r2r_composite R2R run type is only supported for the wasm_coreclr runtime type")

    working_dir = os.path.join(args.performance_repo_dir, "CorrelationStaging") # folder in which the payload and workitem directories will be made
    work_item_dir = os.path.join(working_dir, "workitem", "") # Folder in which the work item commands will be run in
    payload_dir = os.path.join(working_dir, "payload", "") # Uploaded folder containing everything needed to run the performance test
    root_payload_dir = os.path.join(payload_dir, "root") # folder that will get copied into the root of the payload directory

    # clear payload directory
    if os.path.exists(working_dir):
        getLogger().info("Clearing existing payload directory")
        shutil.rmtree(working_dir)

    # ensure directories exist
    os.makedirs(work_item_dir, exist_ok=True)
    os.makedirs(root_payload_dir, exist_ok=True)

    # Include a copy of the whole performance in the payload directory
    performance_payload_dir = os.path.join(payload_dir, "performance")
    getLogger().info("Copying performance repository to payload directory")
    shutil.copytree(args.performance_repo_dir, performance_payload_dir, ignore=shutil.ignore_patterns("CorrelationStaging", ".git", "artifacts", ".dotnet", ".venv", ".vs"))

    # For ML.NET runs, pre-download the SSWE word-embedding model into the payload so the benchmarks
    # don't have to fetch it from the network on the (flaky) Helix machines. See
    # try_provision_mlnet_resources for details. The matching MICROSOFTML_RESOURCE_PATH env var is
    # set in the Helix pre-commands below when this succeeds.
    mlnet_resources_provisioned = False
    if args.run_kind == "mlnet":
        mlnet_resources_provisioned = try_provision_mlnet_resources(payload_dir)

    if args.internal:
        creator = ""
        scenario_arguments = ["--upload-to-perflab-container"]
        helix_source_prefix = "official"
        if args.helix_access_token is None:
            raise Exception("HelixAccessToken environment variable is not configured")
    else:
        args.helix_access_token = None
        os.environ.pop("HelixAccessToken", None) # in case the environment variable is set on the system already
        creator = args.build_definition_name or ""
        if args.performance_repo_ci:
            creator = "dotnet-performance"
        scenario_arguments = []
        if args.build_reason == "PullRequest":
            helix_source_prefix = "pr"
        else:
            helix_source_prefix = "ci"

    if wasm_aot:
        build_config = f"wasmaot.{build_config}"
    elif wasm:
        build_config = f"wasm.{build_config}"

    if args.run_kind == "android_scenarios":
        if args.runtime_type == "AndroidCoreCLR":
            args.runtime_flavor = "coreclr"
        else:
            raise ValueError("Android scenarios only support the AndroidCoreCLR runtime")
    if args.run_kind == "ios_scenarios":
        if args.runtime_type in ("iOSCoreCLR", "iOSNativeAOT"):
            args.runtime_flavor = "coreclr"
        else:
            raise ValueError("iOS scenarios only support the iOSCoreCLR and iOSNativeAOT runtimes")

    if args.run_kind == "micro" and args.runtime_type == "wasm_coreclr":
        if not args.runtime_flavor:
            args.runtime_flavor = "coreclr"

    configurations = get_run_configurations(
        args.run_kind, args.runtime_type, args.codegen_type, args.pgo_run_type, args.physical_promotion_run_type,
        args.r2r_run_type, args.experiment_name, args.linking_type,
        args.runtime_flavor, args.ios_strip_symbols, args.javascript_engine,
        args.build_config
    )

    ci_setup_arguments = ci_setup.CiSetupArgs(
        channel=channel,
        queue=args.queue,
        build_configs=[f"{k}={v}" for k, v in configurations.items()],
        architecture=args.architecture,
        get_perf_hash=True,
        collect_sdk_repository_commits=args.run_kind in [
            "maui_scenarios_android",
            "maui_scenarios_android_innerloop",
            "maui_scenarios_ios"
        ])

    ci_setup_arguments.build_number = args.build_number
    ci_setup_arguments.only_sanity_check = args.only_sanity_check

    # Detect performance repo branch from AzDO resource metadata and append to PERFLAB_BRANCH if non-main
    # Set DisableNewBranchLogic=true as a queue-time variable to revert to always uploading as main
    disable_branch_logic = os.environ.get("DISABLE_NEW_BRANCH_LOGIC", "").lower() == "true"
    if not disable_branch_logic:
        perf_repo_ref = os.environ.get("PERF_REPO_BRANCH")
        if perf_repo_ref:
            perf_branch = perf_repo_ref.replace("refs/heads/", "").replace("refs/tags/", "")
            if perf_branch and perf_branch != "main":
                ci_setup_arguments.perf_repo_branch = perf_branch

    if branch is not None and not (args.performance_repo_ci and branch == "refs/heads/main"):
        ci_setup_arguments.branch = branch

    if args.perf_repo_hash is not None and not args.performance_repo_ci:
        ci_setup_arguments.repository = f"https://github.com/{args.build_repository_name}"
        ci_setup_arguments.commit_sha = args.perf_repo_hash

        if args.use_local_commit_time:
            get_commit_time_command = RunCommand(["git", "show", "-s", "--format=%ci", args.perf_repo_hash], verbose=True)
            ci_setup_arguments.commit_time = get_commit_time_command.run_and_get_stdout(args.runtime_repo_dir).strip()

    # not_in_lab should stay False for internal dotnet performance CI runs
    if not args.internal and not args.performance_repo_ci:
        ci_setup_arguments.not_in_lab = True

    product_version = None
    if mono_dotnet and not mono_aot:
        if args.framework is None:
            raise Exception("Framework must be specified for Mono dotnet runs")
        
        if args.versions_props_path is None:
            if args.runtime_repo_dir is None:
                raise Exception("Please provide either the product version, a path to Versions.props, or a runtime repo directory")
            args.versions_props_path = os.path.join(args.runtime_repo_dir, "eng", "Versions.props")

        with open(args.versions_props_path) as f:
            for line in f:
                match = re.search(r"ProductVersion>([^<]*)<", line)
                if match:
                    product_version = match.group(1)
                    break
        if product_version is None:
            raise Exception("Unable to find ProductVersion in Versions.props")
        
        mono_dotnet_path = os.path.join(payload_dir, "dotnet-mono")
        getLogger().info("Copying mono dotnet directory to payload directory")
        if args.mono_dotnet_dir is None:
            build_mono_payload(
                mono_dotnet_path, 
                args.os_group, 
                args.framework, 
                args.build_config, 
                args.architecture,
                product_version,
                runtime_repo_dir=args.runtime_repo_dir,
                mono_archive_or_dir=os.path.join(args.libraries_download_dir, "bin") if args.libraries_download_dir else None)
        else:
            shutil.copytree(args.mono_dotnet_dir, mono_dotnet_path, dirs_exist_ok=True)

    v8_version = ""
    wasm_local_package_version = None
    helix_wasm_crossgen2_tasks_dir = None
    wasm_workload_source = normalize_wasm_workload_source(
        args.wasm_workload_source)
    wasm_sdk_cohort = (
        wasm_coreclr
        and args.r2r_run_type in ("r2r", "r2r_composite")
        and wasm_workload_source is not None)
    helix_wasm_workload_source = (
        wasm_workload_source if wasm_sdk_cohort else None)
    if wasm_sdk_cohort and wasm_workload_source:
        parsed_workload_source = urllib.parse.urlparse(wasm_workload_source)
        local_workload_source = (
            urllib.request.url2pathname(parsed_workload_source.path)
            if parsed_workload_source.scheme == "file"
            else os.path.abspath(wasm_workload_source))
        if os.path.isdir(local_workload_source):
            payload_workload_source = os.path.join(
                payload_dir, "wasm-workload-source")
            shutil.copytree(local_workload_source, payload_workload_source)
            helix_wasm_workload_source = (
                "%HELIX_CORRELATION_PAYLOAD%\\wasm-workload-source"
                if args.os_group == "windows"
                else "$HELIX_CORRELATION_PAYLOAD/wasm-workload-source")

    if wasm_coreclr and not wasm_sdk_cohort:
        if args.libraries_download_dir is None:
            raise Exception("Libraries not downloaded for wasm_coreclr runs")
        
        getLogger().info("Building wasm_coreclr payload directory")
        browser_wasm_coreclr_dir = os.path.join(args.libraries_download_dir, "BrowserWasmCoreCLR")
        wasm_local_package_version = build_wasm_coreclr_payload(
            browser_wasm_coreclr_dir,
            payload_dir,
        )
        if args.r2r_run_type == "r2r_composite":
            # Composite needs the artifact's wasm-aware ReadyToRun task shim until
            # dotnet/sdk#56395 reaches the artifact's SDK (dotnet/runtime#135023).
            if os.path.isdir(os.path.join(payload_dir, WASM_CROSSGEN2_TASKS_PAYLOAD_DIR)):
                helix_wasm_crossgen2_tasks_dir = (
                    f"%HELIX_CORRELATION_PAYLOAD%\\{WASM_CROSSGEN2_TASKS_PAYLOAD_DIR}"
                    if args.os_group == "windows"
                    else f"$HELIX_CORRELATION_PAYLOAD/{WASM_CROSSGEN2_TASKS_PAYLOAD_DIR}")
            else:
                getLogger().warning(
                    "BrowserWasmCoreCLR artifact has no Crossgen2Tasks shim; composite R2R "
                    "will use the SDK's ReadyToRun tasks")

    elif wasm and not wasm_coreclr:
        if args.libraries_download_dir is None:
            raise Exception("Libraries not downloaded for wasm runs")
        
        getLogger().info("Copying wasm bundle directory to payload directory")
        browser_wasm_dir = os.path.join(args.libraries_download_dir, "BrowserWasm")
        build_wasm_payload(
            browser_wasm_dir,
            payload_dir,
        )

    if wasm:
        if args.javascript_engine == "v8":
            if args.browser_versions_props_path is None:
                if args.runtime_repo_dir is None:
                    raise Exception("BrowserVersions.props must be present for wasm runs")
                args.browser_versions_props_path = os.path.join(args.runtime_repo_dir, "eng", "testing", "BrowserVersions.props")

            with open(args.browser_versions_props_path) as f:
                for line in f:
                    match = re.search(r"linux_V8Version>([^<]*)<", line)
                    if match:
                        v8_version = match.group(1)
                        v8_version = ".".join(v8_version.split(".")[:3])
                        break
                else:
                    raise Exception("Unable to find v8 version in BrowserVersions.props")

            if args.javascript_engine_path is None:
                args.javascript_engine_path = f"/home/helixbot/.jsvu/bin/v8-{v8_version}"

        if args.javascript_engine_path is None:
            args.javascript_engine_path = f"/home/helixbot/.jsvu/bin/{args.javascript_engine}"

        if not wasm_sdk_cohort:
            ci_setup_arguments.dotnet_path = f"{payload_dir}/dotnet"

    if args.dotnet_version_link is not None:
        if args.dotnet_version_link.startswith("https"): # Version link is a proper url
            if args.dotnet_version_link.endswith(".json"):
                with urllib.request.urlopen(args.dotnet_version_link) as response:
                    values = json.loads(response.read().decode('utf-8'))
                    if "dotnet_version" in values:
                        ci_setup_arguments.dotnet_versions = [values["dotnet_version"]]
                    else:
                        ci_setup_arguments.dotnet_versions = [values["version"]]
            else:
                raise ValueError("Invalid dotnet_version_link provided. Must be a json file if a url.")
        elif os.path.exists(os.path.join(args.performance_repo_dir, args.dotnet_version_link)) and args.dotnet_version_link.endswith("Version.Details.xml"): # version_link is a file in the perf repo
            with open(os.path.join(args.performance_repo_dir, args.dotnet_version_link), encoding="utf-8") as f:
                root = ET.fromstring(f.read())
            dependency = root.find(".//Dependency[@Name='Microsoft.NET.Sdk']")
            if dependency is None: # Older metadata uses an alternate SDK dependency name.
                dependency = root.find(".//Dependency[@Name='Microsoft.Dotnet.Sdk.Internal']")
            if dependency is not None and "Version" in dependency.attrib: # Get the actual version
                ci_setup_arguments.dotnet_versions = [dependency.get("Version", "ERROR: Failed to get version")]
            else:
                raise ValueError("Unable to find dotnet version in the provided xml file")
        else:
            raise ValueError("Invalid dotnet_version_link provided")

    if args.pgo_run_type == "nodynamicpgo":
        ci_setup_arguments.pgo_status = "nodynamicpgo"

    if args.physical_promotion_run_type == "physicalpromotion":
        ci_setup_arguments.physical_promotion_status = "physicalpromotion"

    if args.r2r_run_type == "nor2r":
        ci_setup_arguments.r2r_status = "nor2r"

    ci_setup_arguments.experiment_name = args.experiment_name

    if mono_aot:
        if not args.libraries_download_dir:
            raise Exception("Libraries not downloaded for MonoAOT")

        linux_mono_aot_dir = os.path.join(args.libraries_download_dir, "LinuxMonoAOT")
        monoaot_dotnet_path = os.path.join(payload_dir, "monoaot")

        getLogger().info("Copying MonoAOT build to payload directory")
        build_monoaot_payload(linux_mono_aot_dir, monoaot_dotnet_path, args.architecture)

    use_r2r_interpreter = False
    if args.runtime_type == "coreclr_r2r_interpreter":
        use_r2r_interpreter = True
        if not args.libraries_download_dir:
            raise Exception("Libraries not downloaded for R2R interpreter")

        r2r_interpreter_dir = os.path.join(args.libraries_download_dir, "bin")
        r2r_interpreter_payload = os.path.join(payload_dir, "r2r_interpreter")

        getLogger().info("Copying R2R interpreter build to payload directory")
        build_r2r_interpreter_payload(r2r_interpreter_dir, r2r_interpreter_payload, args.os_group, args.architecture)

    use_core_run = False
    use_baseline_core_run = False
    if not args.performance_repo_ci and args.runtime_type == "coreclr":
        use_core_run = True
        coreroot_payload_dir = os.path.join(payload_dir, "Core_Root")
        if args.core_root_dir is None:
            if args.runtime_repo_dir is None:
                raise Exception("Core_Root directory must be specified for non-performance CI runs")
            
            build_coreroot_payload(
                args.runtime_repo_dir, 
                core_root_dest=coreroot_payload_dir, 
                os_group=args.os_group, 
                architecture=args.architecture,
                libraries_config=args.live_libraries_build_config,
                cross_build=args.cross_build)
        else:
            getLogger().info("Copying Core_Root directory to payload directory")
            shutil.copytree(args.core_root_dir, coreroot_payload_dir, ignore=shutil.ignore_patterns("*.pdb"))

        if args.baseline_core_root_dir is not None:
            use_baseline_core_run = True
            baseline_coreroot_payload_dir = os.path.join(payload_dir, "Baseline_Core_Root")
            getLogger().info("Copying Baseline Core_Root directory to payload directory")
            shutil.copytree(args.baseline_core_root_dir, baseline_coreroot_payload_dir)
    
    if args.maui_version is not None:
        ci_setup_arguments.maui_version = args.maui_version

    if args.built_app_dir is None:
        if args.runtime_repo_dir is not None:
            args.built_app_dir = args.runtime_repo_dir
    
    if args.run_kind == "android_scenarios":
        if args.built_app_dir is None:
            raise Exception("Built apps directory must be present for Android benchmarks")
        getLogger().info("Copying Android apps to payload directory")
        shutil.copy(os.path.join(args.built_app_dir, "androidHelloWorld", "HelloAndroid.apk"), os.path.join(root_payload_dir, "HelloAndroid.apk"))

        android_binlog_dir = os.path.join(root_payload_dir, "androidHelloWorldBinlog")
        shutil.copytree(os.path.join(args.built_app_dir, "androidHelloWorldBinlog"), android_binlog_dir)

        binlog_files = glob(os.path.join(android_binlog_dir, "**", "*.binlog"), recursive=True)
        if binlog_files:
            dest = os.path.join(android_binlog_dir, "msbuild.binlog")
            getLogger().info(f"Moving {binlog_files[0]} to {dest}")
            shutil.move(binlog_files[0], dest)
        ci_setup_arguments.architecture = "arm64"

    if ios_coreclr or ios_nativeaot:
        if args.built_app_dir is None:
            raise Exception("Built apps directory must be present for iOS CoreCLR or NativeAOT benchmarks")
        
        getLogger().info("Copying IOS apps to payload directory")
        ios_hello_world_dir = os.path.join(payload_dir, "iosHelloWorld")
        os.makedirs(ios_hello_world_dir, exist_ok=True) # need to create the dir since the files actually get copied into a child dir
        shutil.copytree(os.path.join(args.built_app_dir, "iosHelloWorld"), os.path.join(ios_hello_world_dir, "iosHelloWorld"))

        ios_hello_world_zip_dir = os.path.join(payload_dir, "iosHelloWorldZip")
        shutil.copytree(os.path.join(args.built_app_dir, "iosHelloWorldZip"), ios_hello_world_zip_dir)

        # Find the zip file in the directory and move it to iOSSampleApp.zip
        zip_files = glob(os.path.join(ios_hello_world_zip_dir, "**", "*.zip"), recursive=True)
        if zip_files:
            dest = os.path.join(ios_hello_world_zip_dir, "iOSSampleApp.zip")
            getLogger().info(f"Moving {zip_files[0]} to {dest}")
            shutil.move(zip_files[0], dest)

        ios_hello_world_binlog_dir = os.path.join(payload_dir, "iosHelloWorldBinlog")
        shutil.copytree(os.path.join(args.built_app_dir, "iosHelloWorldBinlog"), ios_hello_world_binlog_dir)

        binlog_files = glob(os.path.join(ios_hello_world_binlog_dir, "**", "*.binlog"), recursive=True)
        if binlog_files:
            dest = os.path.join(ios_hello_world_binlog_dir, "msbuild.binlog")
            getLogger().info(f"Moving {binlog_files[0]} to {dest}")
            shutil.move(binlog_files[0], dest)

    # ensure work item directory is not empty
    getLogger().info("Copying docs to work item directory so it isn't empty")
    shutil.copytree(os.path.join(args.performance_repo_dir, "docs"), work_item_dir, dirs_exist_ok=True)

    if args.os_group == "windows":
        agent_python = "python"
    else:
        agent_python = "python3"

    helix_pre_commands = get_pre_commands(
        args.os_group,
        args.os_distro,
        args.internal,
        args.runtime_type,
        args.codegen_type,
        args.build_config,
        v8_version,
        wasm_local_package_version,
        helix_wasm_workload_source,
        helix_wasm_crossgen2_tasks_dir,
        use_legacy_trace=args.run_kind != "msbuild_scenarios")
    helix_post_commands = get_post_commands(args.os_group, args.internal, args.runtime_type)

    # Point ML.NET at the SSWE model that was pre-downloaded into the correlation payload above, so it
    # loads the word embedding from disk instead of downloading it at benchmark runtime (which hangs
    # the work item on Helix). %HELIX_CORRELATION_PAYLOAD% is expanded by the shell at run time.
    if mlnet_resources_provisioned:
        if args.os_group == "windows":
            helix_pre_commands += [f"set \"MICROSOFTML_RESOURCE_PATH=%HELIX_CORRELATION_PAYLOAD%\\{MLNET_RESOURCES_PAYLOAD_SUBDIR}\""]
        else:
            helix_pre_commands += [f"export MICROSOFTML_RESOURCE_PATH=\"$HELIX_CORRELATION_PAYLOAD/{MLNET_RESOURCES_PAYLOAD_SUBDIR}\""]

    ci_setup_arguments.local_build = args.local_build

    if args.affinity != "0":
        ci_setup_arguments.affinity = args.affinity

    # Enable overhead evaluation for WASM jobs where method-call overhead is significant (1-10ns)
    if wasm:
        args.run_env_vars["PERFLAB_EVALUATE_OVERHEAD"] = "1"

    # Set device name from machine pool for mobile queues
    if args.machine_pool and args.queue and args.queue in (
        "Windows.11.Amd64.Pixel.Perf",
        "Windows.11.Amd64.Pixel.10.Perf",
        "Windows.11.Amd64.Galaxy.Lowend.Perf",
        "Mac.iPhone.17.Perf",
    ):
        args.run_env_vars["DEVICE_NAME"] = args.machine_pool

    if args.run_env_vars:
        ci_setup_arguments.run_env_vars = [f"{k}={v}" for k, v in args.run_env_vars.items()]

    ci_setup_arguments.target_windows = args.os_group == "windows"

    ci_setup_arguments.output_file = os.path.join(root_payload_dir, "machine-setup")
    if args.is_scenario or wasm_sdk_cohort:
        ci_setup_arguments.install_dir = os.path.join(payload_dir, "dotnet")
    elif wasm_coreclr:
        # For wasm_coreclr, we already have the SDK in the payload - skip downloading
        wasm_dotnet_path = os.path.join(payload_dir, "dotnet")
        ci_setup_arguments.dotnet_path = wasm_dotnet_path
        ci_setup_arguments.install_dir = wasm_dotnet_path
    else:
        tools_dir = os.path.join(performance_payload_dir, "tools")
        ci_setup_arguments.install_dir = os.path.join(tools_dir, "dotnet", args.architecture)

    ci_setup_arguments.framework = args.framework

    if args.msbuild_scenario_inputs is not None:
        if (not args.is_scenario or args.run_kind != "msbuild_scenarios"
                or args.os_group not in ("windows", "linux") or args.architecture != "x64"
                or args.dotnet_version_link is not None or args.channel != "main"):
            raise ValueError("MSBuild inputs require Windows/Linux x64 msbuild_scenarios on channel main.")
        from msbuild_inputs import configure_inputs
        from msbuild_catalog import select_scenarios
        selected = select_scenarios(args.msbuild_scenarios.strip(), args.os_group)
        configure_inputs(args.msbuild_scenario_inputs, payload_dir, ci_setup_arguments, args.os_group,
                         {item["asset"] for item in selected})
        set_environment_variable("DOTNET_CLI_ENABLEAOT", "0")
        set_environment_variable("MSBuildScenarioFilter", ",".join(item["name"] for item in selected))
        if args.msbuild_iterations is not None and not 1 <= args.msbuild_iterations <= 2_147_483_647:
            raise ValueError("MSBuild iteration override must be positive and fit Int32.")
        set_environment_variable("MSBuildIterationArguments",
                                 f"--iterations {args.msbuild_iterations}" if args.msbuild_iterations else "")

    if args.msbuild_collect_linux:
        if args.msbuild_scenario_inputs is None or args.os_group != "linux":
            raise ValueError("collect-linux requires Linux MSBuild scenario inputs.")
        tool_manifest = os.path.join(args.performance_repo_dir, ".config", "dotnet-tools.json")
        with open(tool_manifest) as manifest_file:
            trace_version = json.load(manifest_file)["tools"]["dotnet-trace"]["version"]
        RunCommand([
            os.path.join(ci_setup_arguments.dotnet_path, "dotnet"), "tool", "install",
            "dotnet-trace", "--version", trace_version,
            "--allow-roll-forward",
            "--tool-path", os.path.join(payload_dir, "dotnet-trace")], verbose=True).run()
        scenario_arguments += ["--collect-linux"]

    if args.perf_repo_hash is not None and args.performance_repo_ci:
        ci_setup_arguments.perf_hash = args.perf_repo_hash

    # Make a backup of the global.json file as we need to restore it before we send to helix
    global_json_path = os.path.join(args.performance_repo_dir, "global.json")
    global_json_backup_path = f"{global_json_path}.bak"
    shutil.copy(global_json_path, global_json_backup_path)
    
    ci_setup.main(ci_setup_arguments)

    # ci_setup may modify global.json, so we should copy it across to the payload directory if that happens
    # TODO: Refactor this when we eventually remove the dependency on ci_setup.py directly from the runtime repository.
    getLogger().info("Copying global.json to payload directory")
    shutil.copy(global_json_path, os.path.join(performance_payload_dir, 'global.json'))

    # Building CertHelper needs to happen here as we need it on every run. This also means that we will need to move the calculation
    # of the parameters needed outside of the if block

    framework = os.environ["PERFLAB_Framework"]
    os.environ["PERFLAB_TARGET_FRAMEWORKS"] = framework
    # Workload lanes must retain their coherent SDK-selected pack versions.
    if not args.is_scenario and args.runtime_type in ("coreclr", "coreclr_r2r_interpreter", "mono"):
        provision_downlevel_targeting_packs(
            performance_payload_dir,
            ci_setup_arguments.dotnet_path or ci_setup_arguments.install_dir,
            framework,
            args.os_group)
    if args.os_group == "windows":
        runtime_id = f"win-{args.architecture}"
    elif args.os_group == "osx":
        runtime_id = f"osx-{args.architecture}"
    else:
        runtime_id = "linux" + (f"{args.os_sub_group.replace('_', '-')}" if args.os_sub_group else "") + f"-{args.architecture}"

    dotnet_executable_path = os.path.join(ci_setup_arguments.dotnet_path or ci_setup_arguments.install_dir, "dotnet")
    ci_artifacts_log_dir = os.path.join(args.performance_repo_dir, 'artifacts', 'log', build_config)
    daily_sdk_build_feed = get_daily_sdk_build_feed(
        ci_setup_arguments.dotnet_path or ci_setup_arguments.install_dir)
    if daily_sdk_build_feed:
        add_package_source(
            os.path.join(performance_payload_dir, "NuGet.config"), "daily-sdk-build", daily_sdk_build_feed)

    def publish_dotnet_app_to_payload(payload_dir_name: str, csproj_path: str, self_contained: bool = True,
                                      *, disable_node_reuse: bool = False):
        RunCommand([
            dotnet_executable_path, "publish", 
            "-c", "Release", 
            "-o", os.path.join(payload_dir, payload_dir_name),
            "-f", framework,
            "-r", runtime_id,
            "--self-contained" if self_contained else "",
            f"-p:RestoreAdditionalProjectSources={daily_sdk_build_feed}" if daily_sdk_build_feed else "",
            "-p:UseLegacyPerfCollect=false" if args.run_kind == "msbuild_scenarios" else "",
            csproj_path,
            *(["/nodeReuse:false"] if disable_node_reuse else []),
            f"/bl:{os.path.join(ci_artifacts_log_dir, f'{payload_dir_name}.binlog')}",
            "-p:DisableTransitiveFrameworkReferenceDownloads=true"],
            verbose=True).run()

    # CertHelper runs before the scenario-wide node reuse setting. On Windows a
    # reusable node can lock hostfxr.dll when the x64 SDK is replaced with ARM64.
    publish_dotnet_app_to_payload(
        "certhelper",
        os.path.join(args.performance_repo_dir, "src", "tools", "CertHelper", "CertHelper.csproj"),
        disable_node_reuse=args.is_scenario and args.os_group == "windows" and args.architecture == "arm64")

    if args.is_scenario:
        set_environment_variable("DOTNET_ROOT", ci_setup_arguments.install_dir, save_to_pipeline=True)
        getLogger().info(f"Set DOTNET_ROOT to {ci_setup_arguments.install_dir}")

        new_path = f"{ci_setup_arguments.install_dir}{os.pathsep}{os.environ['PATH']}"
        set_environment_variable("PATH", new_path, save_to_pipeline=True)
        getLogger().info(f"Set PATH to {new_path}")

        os.environ["MSBUILDDISABLENODEREUSE"] = "1" # without this, MSbuild will be kept alive

        # build Startup
        publish_dotnet_app_to_payload("startup", os.path.join(args.performance_repo_dir, "src", "tools", "ScenarioMeasurement", "Startup", "Startup.csproj"))

        # build SizeOnDisk
        publish_dotnet_app_to_payload("SOD", os.path.join(args.performance_repo_dir, "src", "tools", "ScenarioMeasurement", "SizeOnDisk", "SizeOnDisk.csproj"))
        
        if args.performance_repo_ci:
            if args.run_kind != "msbuild_scenarios":
                publish_dotnet_app_to_payload(
                    "MemoryConsumption",
                    os.path.join(args.performance_repo_dir, "src", "tools", "ScenarioMeasurement", "MemoryConsumption", "MemoryConsumption.csproj"))
                publish_dotnet_app_to_payload(
                    "PerfLabGenericEventSourceForwarder",
                    os.path.join(args.performance_repo_dir, "src", "tools", "PerfLabGenericEventSourceForwarder", "PerfLabGenericEventSourceForwarder", "PerfLabGenericEventSourceForwarder.csproj"),
                    self_contained=False)
                if args.os_group != "windows" and args.os_group != "osx" and args.os_version == "2204":
                    RunCommand([
                        os.path.join(args.performance_repo_dir, "src", "tools", "PerfLabGenericEventSourceLTTngProvider", "build.sh"),
                        "-o", os.path.join(payload_dir, "PerfLabGenericEventSourceForwarder")],
                        verbose=True).run()
            
            # copy PDN
            if args.os_group == "windows" and args.architecture != "x86" and args.pdn_path is not None:
                pdn_dest = os.path.join(payload_dir, "PDN")
                pdn_file_path = os.path.join(pdn_dest, "PDN.zip")
                getLogger().info(f"Copying PDN from {args.pdn_path} to {pdn_file_path}")
                os.makedirs(pdn_dest, exist_ok=True)
                shutil.copyfile(args.pdn_path, pdn_file_path)

            # create a copy of the environment since we want these to only be set during the following invocation
            environ_copy = os.environ.copy()

            os.environ["CorrelationPayloadDirectory"] = payload_dir
            os.environ["Architecture"] = args.architecture
            os.environ["TargetsWindows"] = "true" if args.os_group == "windows" else "false"
            os.environ["HelixTargetQueues"] = args.queue
            os.environ["Python"] = agent_python
            os.environ["RuntimeFlavor"] = args.runtime_flavor or ''
            os.environ["CodegenType"] = args.codegen_type or ''
            os.environ["BuildConfig"] = args.build_config or DEFAULT_BUILD_CONFIG

            # TODO: See if these commands are needed for linux as they were being called before but were failing.
            if args.os_group == "windows" or args.os_group == "osx":
                break_system_packages = ["--break-system-packages"] if args.os_group == "osx" else []
                RunCommand([*(agent_python.split(" ")), "-m", "pip", "install", *break_system_packages, "--user", "--upgrade", "pip"]).run()
                RunCommand([*(agent_python.split(" ")), "-m", "pip", "install", *break_system_packages, "--user", "urllib3==1.26.19"]).run()
                RunCommand([*(agent_python.split(" ")), "-m", "pip", "install", *break_system_packages, "--user", "requests"]).run()

            scenarios_path = os.path.join(args.performance_repo_dir, "src", "scenarios")
            script_path = os.path.join(args.performance_repo_dir, "scripts")
            os.environ["PYTHONPATH"] = f"{os.environ.get('PYTHONPATH', '')}{os.pathsep}{script_path}{os.pathsep}{scenarios_path}"
            getLogger().info(f"PYTHONPATH={os.environ['PYTHONPATH']}")

            os.environ["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
            os.environ["DOTNET_MULTILEVEL_LOOKUP"] = "0"
            os.environ["UseSharedCompilation"] = "false"

            getLogger().info("Current dotnet directory: %s", ci_setup_arguments.install_dir)
            getLogger().info("If more than one version exist in this directory, usually the latest runtime and sdk will be used.")

            # PreparePayloadWorkItems is only available for scenarios runs defined inside the performance repo
            RunCommand([
                "dotnet", "msbuild", args.project_file, 
                "/restore", 
                "/t:PreparePayloadWorkItems",
                f"/bl:{os.path.join(ci_artifacts_log_dir, 'PrepareWorkItemPayloads.binlog')}",
                f"/p:ArtifactsLogDir={ci_artifacts_log_dir}"],
                verbose=True).run()
            
            # Search for additional binlogs generated by the maui scenarios prepare payload work items to copy to the artifacts log dir
            if args.run_kind in ["maui_scenarios_android", "maui_scenarios_ios", "maui_scenarios_android_innerloop"]:
                for binlog_path in glob(os.path.join(payload_dir, "scenarios_out", "**", "*.binlog"), recursive=True):
                    shutil.copy(binlog_path, ci_artifacts_log_dir)

            # restore env vars
            os.environ.update(environ_copy)

        getLogger().info("Copying NuGet.config, shared, and staticdeps to payload directory")
        shutil.copy(os.path.join(performance_payload_dir, "NuGet.config"), os.path.join(root_payload_dir, "NuGet.config"))
        shutil.copytree(os.path.join(performance_payload_dir, "scripts"), os.path.join(payload_dir, "scripts"))
        shutil.copytree(os.path.join(performance_payload_dir, "src", "scenarios", "shared"), os.path.join(payload_dir, "shared"))
        shutil.copytree(os.path.join(performance_payload_dir, "src", "scenarios", "staticdeps"), os.path.join(payload_dir, "staticdeps"))
        
        if args.architecture == "arm64":
            dotnet_dir = os.path.join(ci_setup_arguments.install_dir, "")
            arm64_dotnet_dir = os.path.join(args.performance_repo_dir, "tools", "dotnet", "arm64")
            getLogger().info(f"Copying arm64 dotnet directory to payload dotnet directory")
            shutil.rmtree(dotnet_dir)
            shutil.copytree(arm64_dotnet_dir, dotnet_dir)

        # Zip the workitem directory (for xharness (mobile) based workitems)
        if args.run_kind == "ios_scenarios" or args.run_kind == "android_scenarios":
            getLogger().info("Zipping workitem directory for app bundle")
            with tempfile.TemporaryDirectory() as temp_dir:
                archive_path = shutil.make_archive(os.path.join(temp_dir, 'workitem'), 'zip', work_item_dir)
                shutil.move(archive_path, f"{work_item_dir}.zip")

    def get_bdn_args_for_coreroot_dir(coreroot_dir: Optional[str]):
        return get_bdn_arguments(
            args.run_categories,
            args.internal,
            args.os_group,
            args.runtime_type,
            args.codegen_type,
            args.only_sanity_check,
            args.affinity,
            args.experiment_name,
            args.javascript_engine,
            args.javascript_engine_path,
            product_version,
            coreroot_dir,
            args.extra_bdn_args,
            framework=framework
        )

    bdn_arguments = get_bdn_args_for_coreroot_dir(coreroot_dir="Core_Root" if use_core_run else None)
    baseline_bdn_arguments = [] if use_baseline_core_run else get_bdn_args_for_coreroot_dir(coreroot_dir="Baseline_Core_Root")

    if args.os_group == "windows":
        bdn_artifacts_directory = "%HELIX_WORKITEM_UPLOAD_ROOT%\\BenchmarkDotNet.Artifacts"
        bdn_baseline_artifacts_dir = "%HELIX_WORKITEM_UPLOAD_ROOT%\\BenchmarkDotNet.Artifacts_Baseline"
    else:
        bdn_artifacts_directory = "$HELIX_WORKITEM_UPLOAD_ROOT/BenchmarkDotNet.Artifacts"
        bdn_baseline_artifacts_dir = "$HELIX_WORKITEM_UPLOAD_ROOT/BenchmarkDotNet.Artifacts_Baseline"
    
    perf_lab_framework = os.environ['PERFLAB_Framework']

    def get_work_item_command_for_artifact_dir(artifact_dir: str):
        assert args.target_csproj is not None
        return get_work_item_command(
            args.os_group,
            args.target_csproj,
            args.architecture,
            perf_lab_framework,
            args.internal,
            wasm,
            artifact_dir,
            wasm_coreclr,
            wasm_coreclr and args.r2r_run_type == "r2r",
            args.only_sanity_check,
            helix_wasm_workload_source,
            wasm_coreclr and args.r2r_run_type == "r2r_composite")
    
    work_item_command = get_work_item_command_for_artifact_dir(bdn_artifacts_directory)
    baseline_work_item_command = get_work_item_command_for_artifact_dir(bdn_baseline_artifacts_dir)

    work_item_timeout = timedelta(hours=6)
    if args.only_sanity_check:
        work_item_timeout = timedelta(hours=1.5)

    helix_results_destination_dir=os.path.join(args.performance_repo_dir, "artifacts", "helix-results")

    compare_command = None
    fail_on_test_failure = True
    if args.compare:
        fail_on_test_failure = False        
        if args.os_group == "windows":
            dotnet_exe = f"%HELIX_WORKITEM_ROOT%\\performance\\tools\\dotnet\\{args.architecture}\\dotnet.exe"
            results_comparer = "%HELIX_WORKITEM_ROOT%\\performance\\src\\tools\\ResultsComparer\\ResultsComparer.csproj"
            threshold = "2%%"
            xml_results = "%HELIX_WORKITEM_ROOT%\\testResults.xml"
        else:
            dotnet_exe = f"$HELIX_WORKITEM_ROOT/performance/tools/dotnet/{args.architecture}/dotnet"
            results_comparer = "$HELIX_WORKITEM_ROOT/performance/src/tools/ResultsComparer/ResultsComparer.csproj"
            threshold = "2%"
            xml_results = "$HELIX_WORKITEM_ROOT/testResults.xml"

        compare_command = [
            dotnet_exe, "run",
            "-f", perf_lab_framework,
            "-p", results_comparer,
            "--base", bdn_baseline_artifacts_dir,
            "--diff", bdn_artifacts_directory,
            "--threshold", threshold,
            "--xml", xml_results]
        
    # Restore original global.json from backup before sending to Helix
    shutil.copy(global_json_backup_path, global_json_path)

    perf_send_to_helix_args = PerfSendToHelixArgs(
        helix_source=f"{helix_source_prefix}/{args.build_repository_name}/{args.build_source_branch}",
        helix_type=helix_type,
        helix_access_token=args.helix_access_token,
        helix_target_queues=[args.queue],
        helix_pre_commands=helix_pre_commands,
        helix_post_commands=helix_post_commands,
        creator=creator,
        architecture=args.architecture,
        work_item_timeout=work_item_timeout,
        work_item_dir=work_item_dir,
        correlation_payload_dir=payload_dir,
        project_file=args.project_file,
        build_config=build_config,
        performance_repo_dir=args.performance_repo_dir,
        helix_build=args.build_number,
        partition_count=args.partition_count,
        runtime_flavor=args.runtime_flavor or "",
        codegen_type=args.codegen_type or "",
        linking_type=args.linking_type or "",
        target_csproj=args.target_csproj,
        work_item_command=work_item_command or None,
        baseline_work_item_command=baseline_work_item_command or None,
        bdn_arguments=bdn_arguments or None,
        baseline_bdn_arguments=baseline_bdn_arguments or None,
        download_files_from_helix=True,
        targets_windows=args.os_group == "windows",
        helix_results_destination_dir=helix_results_destination_dir,
        python=agent_python,
        affinity=args.affinity,
        compare=args.compare,
        compare_command=compare_command,
        only_sanity_check=args.only_sanity_check,
        ios_strip_symbols=args.ios_strip_symbols,
        fail_on_test_failure=fail_on_test_failure,
        scenario_arguments=scenario_arguments or None)
    
    if args.send_to_helix:
        perf_send_to_helix(perf_send_to_helix_args)

        results_glob = os.path.join(helix_results_destination_dir, '**', '*perf-lab-report.json')
        all_results: list[Any] = []
        for result_file in glob(results_glob, recursive=True):
            with open(result_file, 'r', encoding="utf8") as report_file:
                all_results.extend(json.load(report_file))

        output_counters_for_crank(all_results)
    else:
        # expose environment variables to CI for sending to helix
        perf_send_to_helix_args.set_environment_variables(save_to_pipeline=True)

        

def main(argv: list[str]):
    setup_loggers(verbose=True)

    try:
        args: dict[str, Any] = {}

        i = 1
        while i < len(argv):
            key = argv[i]
            bool_args = {
                "--internal": "internal",
                "--physical-promotion": "physical_promotion_run_type",
                "--is-scenario": "is_scenario",
                "--local-build": "local_build",
                "--compare": "compare",
                "--ios-strip-symbols": "ios_strip_symbols",
                "--send-to-helix": "send_to_helix",
                "--performance-repo-ci": "performance_repo_ci",
                "--only-sanity": "only_sanity_check",
                "--use-local-commit-time": "use_local_commit_time",
                "--cross-build": "cross_build",
                "--msbuild-collect-linux": "msbuild_collect_linux"
            }

            if key in bool_args:
                args[bool_args[key]] = True
                i += 1
                continue

            simple_arg_map = {
                "--queue": "queue",
                "--framework": "framework",
                "--run-kind": "run_kind",
                "--architecture": "architecture",
                "--core-root-dir": "core_root_dir",
                "--baseline-core-root-dir": "baseline_core_root_dir",
                "--performance-repo-dir": "performance_repo_dir",
                "--mono-dotnet-dir": "mono_dotnet_dir",
                "--msbuild-scenario-inputs": "msbuild_scenario_inputs",
                "--msbuild-scenarios": "msbuild_scenarios",
                "--libraries-download-dir": "libraries_download_dir",
                "--versions-props-path": "versions_props_path",
                "--browser-versions-props-path": "browser_versions_props_path",
                "--built-app-dir": "built_app_dir",
                "--helix-access-token": "helix_access_token",
                "--project-file": "project_file",
                "--build-repository-name": "build_repository_name",
                "--build-source-branch": "build_source_branch",
                "--build-number": "build_number",
                "--pgo-run-type": "pgo_run_type",
                "--r2r-run-type": "r2r_run_type",
                "--codegen-type": "codegen_type",
                "--linking-type": "linking_type",
                "--runtime-type": "runtime_type",
                "--run-categories": "run_categories",
                "--extra-bdn-args": "extra_bdn_args",
                "--affinity": "affinity",
                "--os-group": "os_group",
                "--os-sub-group": "os_sub_group",
                "--os-distro": "os_distro",
                "--runtime-flavor": "runtime_flavor",
                "--javascript-engine": "javascript_engine",
                "--experiment-name": "experiment_name",
                "--channel": "channel",
                "--perf-hash": "perf_hash",
                "--os-version": "os_version",
                "--dotnet-version-link": "dotnet_version_link",
                "--wasm-workload-source": "wasm_workload_source",
                "--target-csproj": "target_csproj",
                "--pdn-path": "pdn_path",
                "--runtime-repo-dir": "runtime_repo_dir",
                "--logical-machine": "logical_machine",
                "--machine-pool": "machine_pool",
                "--build-config": "build_config",
                "--live-libraries-build-config": "live_libraries_build_config"
            }

            if key in simple_arg_map:
                arg_name = simple_arg_map[key]
                val = argv[i + 1]
            elif key in ("--partition-count", "--msbuild-iterations"):
                arg_name = "partition_count" if key == "--partition-count" else "msbuild_iterations"
                val = int(argv[i + 1])
            elif key == "--run-env-vars":
                val = {}
                while i < len(argv):
                    i += 1
                    arg = argv[i]
                    if arg.startswith("--"):
                        break
                    k, v = arg.split("=")
                    val[k] = v
                args["run_env_vars"] = val
                continue
            else:
                raise Exception(f"Invalid argument: {key}")

            args[arg_name] = val
            i += 2

        run_performance_job(RunPerformanceJobArgs(**args))
        return 0
    except CalledProcessError as ex:
        getLogger().error('Command: "%s", exited with status: %s', ex.cmd, ex.returncode)
    except IOError as ex:
        getLogger().error("I/O error (%s): %s: %s", ex.errno, ex.strerror, ex.filename)
    except Exception:
        getLogger().error('Unexpected error: %s', sys.exc_info()[0])
        getLogger().error(format_exc())
    return 1

if __name__ == "__main__":
    return_code = main(sys.argv)
    sys.exit(return_code)
