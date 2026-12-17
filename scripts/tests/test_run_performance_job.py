import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest

import scripts.benchmarks_ci as benchmarks_ci
import scripts.run_performance_job as job
from scripts.run_performance_job import APT_LOCK_TIMEOUT_OPTION, get_bdn_arguments, get_pre_commands


def test_runtime_x86_setup_uses_performance_sdk_policy(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    perf = runtime / "performance"
    (perf / "docs").mkdir(parents=True)
    core_root = runtime / "Core_Root"
    core_root.mkdir()
    harness = perf / "src" / "harness" / "BenchmarkDotNet.Extensions"
    harness.mkdir(parents=True)
    (harness / "BenchmarkDotNet.Extensions.csproj").write_text(
        "<Project><PropertyGroup><TargetFramework>net12.0</TargetFramework></PropertyGroup></Project>")

    daily = "12.0.100-alpha.1.26568.110"
    runtime_policy = '{"sdk":{"version":"12.0.100-alpha.1.26609.104","rollForward":"major"}}'
    perf_policy = '{"sdk":{"version":"12.0.100-alpha.1.26527.106","rollForward":"major"}}'
    (runtime / "global.json").write_text(runtime_policy)
    (perf / "global.json").write_text(perf_policy)
    monkeypatch.chdir(runtime)
    monkeypatch.delenv("HelixAccessToken", raising=False)
    monkeypatch.setenv("PERFLAB_Framework", "")
    monkeypatch.setattr(job, "setup_loggers", Mock())
    monkeypatch.setattr(job, "set_environment_variable", Mock())
    monkeypatch.setattr(job.ci_setup, "setup_loggers", Mock())
    monkeypatch.setattr(job.ci_setup, "check_output", Mock(return_value=b"perf-sha\n"))
    monkeypatch.setattr(job.ci_setup.dotnet, "get_commit_date", Mock(return_value="2026-12-15T00:00:00Z"))
    monkeypatch.setattr(job.ci_setup.dotnet, "info", Mock())

    payload = perf / "CorrelationStaging" / "payload"
    perf_payload = payload / "performance"
    dotnet_root = perf_payload / "tools" / "dotnet" / "x86"
    sdk = dotnet_root / "sdk" / daily
    def install_daily_sdk(**kwargs):
        sdk.mkdir(parents=True)
        (sdk / ".version").write_text(f"sdk-sha\n{daily}\nwin-x86\n{daily}\n")
        (sdk / "Microsoft.NETCoreSdk.BundledVersions.props").write_text(
            "<Project><PropertyGroup><BundledNETCoreAppPackageVersion>12.0.0-alpha</BundledNETCoreAppPackageVersion>"
            "</PropertyGroup></Project>")

    install = Mock(side_effect=install_daily_sdk)
    monkeypatch.setattr(job.ci_setup, "init_tools", install)
    probes = []
    dotnet_exe = dotnet_root / ("dotnet.exe" if sys.platform == "win32" else "dotnet")

    def dotnet_info(command):
        cwd = Path.cwd()
        probes.append((cwd, command))
        installed = f"  {daily} [{sdk.parent}]\n"
        if (cwd / "global.json").read_text() == perf_policy:
            return f" Base Path:   {sdk}\n{installed}".encode()
        return installed.encode()

    monkeypatch.setattr(job.dotnet, "check_output", dotnet_info)
    publish = Mock()
    publish.return_value.run.side_effect = RuntimeError("stop before publishing CertHelper")
    monkeypatch.setattr(job, "RunCommand", publish)
    args = job.RunPerformanceJobArgs(
        run_kind="micro", runtime_type="coreclr", architecture="x86", os_group="windows",
        channel="main", queue="test-queue", performance_repo_dir=str(perf), runtime_repo_dir=str(runtime),
        core_root_dir=str(core_root), perf_repo_hash="runtime-sha", build_repository_name="dotnet/runtime",
        local_build=True)

    with pytest.raises(RuntimeError, match="stop before publishing CertHelper"):
        job.run_performance_job(args)

    assert probes == [(perf, ["dotnet", "--info"]), (perf_payload, [str(dotnet_exe), "--info"]),
                      (perf_payload, [str(dotnet_exe), "--info"])]
    install.assert_called_once_with(architecture="x86", dotnet_versions=[], channel="main",
                                    verbose=True, install_dir=str(dotnet_root))
    setup = (payload / "root" / "machine-setup.cmd").read_text()
    assert f'set "DOTNET_VERSION={daily}"' in setup
    assert 'set "PERFLAB_HASH=runtime-sha"' in setup
    assert (perf_payload / "global.json").read_text() == perf_policy
    assert (runtime / "global.json").read_text() == runtime_policy
    assert publish.call_args.args[0][:2] == [str(dotnet_root / "dotnet"), "publish"]
    publish.return_value.run.assert_called_once_with(str(perf))
    assert Path.cwd() == runtime


@pytest.mark.parametrize("runtime_type", ["AndroidMono", "iOSMono"])
def test_retired_mobile_mono_fails_before_payload_preparation(tmp_path, monkeypatch, runtime_type):
    monkeypatch.setattr(job, "setup_loggers", Mock())
    copy_payload = Mock()
    monkeypatch.setattr(job.shutil, "copytree", copy_payload)
    args = job.RunPerformanceJobArgs(
        run_kind="android_scenarios" if runtime_type == "AndroidMono" else "ios_scenarios",
        runtime_type=runtime_type,
        architecture="arm64",
        os_group="osx",
        performance_repo_dir=str(tmp_path),
        queue="test-queue",
    )

    with pytest.raises(ValueError, match=f"{runtime_type} performance scenarios are no longer supported"):
        job.run_performance_job(args)

    copy_payload.assert_not_called()
    assert not (tmp_path / "CorrelationStaging").exists()


@pytest.mark.parametrize(("run_kind", "runtime_type", "codegen_type", "linking_type"), [
    ("android_scenarios", "AndroidCoreCLR", "JIT", ""),
    ("android_scenarios", "AndroidCoreCLR", "JIT", "static"),
    ("android_scenarios", "AndroidCoreCLR", "R2R", ""),
    ("ios_scenarios", "iOSCoreCLR", "Interpreter", ""),
    ("ios_scenarios", "iOSCoreCLR", "R2R", ""),
    ("ios_scenarios", "iOSNativeAOT", "NativeAOT", ""),
])
def test_mobile_coreclr_result_configurations_are_preserved(
        run_kind, runtime_type, codegen_type, linking_type):
    configurations = job.get_run_configurations(
        run_kind=run_kind,
        runtime_type=runtime_type,
        codegen_type=codegen_type,
        linking_type=linking_type,
        runtime_flavor="coreclr",
        ios_strip_symbols=True,
    )

    expected = {
        "CompilationMode": "Tiered",
        "RunKind": run_kind,
        "CodegenType": codegen_type,
        "RuntimeType": "coreclr",
    }
    if run_kind == "android_scenarios":
        expected["LinkingType"] = linking_type
    else:
        expected["iOSStripSymbols"] = "True"
    assert configurations == expected


@pytest.mark.parametrize("run_kind", ["android_scenarios", "ios_scenarios"])
def test_runtime_sample_app_result_configuration_rejects_mono(run_kind):
    with pytest.raises(ValueError, match="only support CoreCLR"):
        job.get_run_configurations(
            run_kind=run_kind,
            runtime_type="AndroidMono" if run_kind == "android_scenarios" else "iOSMono",
            codegen_type="AOT",
            runtime_flavor="mono",
        )


@pytest.mark.parametrize("run_kind", ["maui_scenarios_android", "maui_scenarios_ios"])
def test_maui_mono_result_configuration_is_unchanged(run_kind):
    assert job.get_run_configurations(
        run_kind=run_kind,
        runtime_type="coreclr",
        codegen_type="AOT",
        runtime_flavor="mono",
    ) == {
        "CompilationMode": "Tiered",
        "RunKind": run_kind,
        "CodegenType": "AOT",
        "RuntimeType": "mono",
    }


@pytest.mark.parametrize("os_group", ["windows", "linux"])
@pytest.mark.parametrize(("framework", "runtime"), [
    ("net11.0", "r2r11_0"), ("net12.0", "r2r12_0"),
])
def test_r2r_interpreter_matches_target_and_preserves_toolchain(os_group, framework, runtime):
    arguments = get_bdn_arguments(
        run_categories="libraries",
        internal=True,
        os_group=os_group,
        runtime_type="coreclr_r2r_interpreter",
        codegen_type="Interpreter",
        framework=framework,
    )

    assert arguments[arguments.index("--runtimes") + 1] == runtime
    assert arguments[arguments.index("--msbuild-arguments") + 1] == (
        "/p:PublishReadyToRunCrossgen2ExtraArgs=--target-allows-runtime-code-generation:false")
    prefix = (
        "%HELIX_CORRELATION_PAYLOAD%\\r2r_interpreter\\" if os_group == "windows"
        else "$HELIX_CORRELATION_PAYLOAD/r2r_interpreter/")
    assert arguments[arguments.index("--customruntimepack") + 1] == prefix + "runtimepack"
    assert arguments[arguments.index("--aotcompilerpath") + 1] == prefix + "crossgen2"


@pytest.mark.parametrize(("os_group", "queue"), [
    ("windows", "Windows.11.Amd64.Wombat.Perf"),
    ("linux", "AzureLinux.3.Amd64.Wombat.Perf"),
])
def test_wombat_logical_machine_maps_to_its_own_queue(os_group, queue):
    assert job.logical_machine_to_queue("perfwombat", True, os_group, "x64") == queue


@pytest.mark.parametrize(("os_group", "internal", "queue", "os_distro"), [
    ("linux", True, "AzureLinux.3.Amd64.Wombat.Perf", "azurelinux"),
    ("linux", False, "Ubuntu.2204.Amd64.Open", "ubuntu"),
    ("windows", False, "Windows.10.Amd64.ClientRS4.DevEx.15.8.Open", None),
])
def test_os_distro_follows_the_resolved_queue(os_group, internal, queue, os_distro):
    args = job.RunPerformanceJobArgs(
        run_kind="micro", architecture="x64", os_group=os_group, performance_repo_dir=".",
        logical_machine="perfwombat", os_distro="azurelinux", internal=internal)

    job.resolve_queue(args)

    assert (args.queue, args.os_distro) == (queue, os_distro)


def test_r2r_interpreter_requires_an_explicit_framework():
    with pytest.raises(ValueError, match="target framework is required"):
        get_bdn_arguments(
            run_categories="libraries",
            internal=True,
            os_group="windows",
            runtime_type="coreclr_r2r_interpreter",
            codegen_type="Interpreter",
        )


def get_generated_apt_commands(*, internal: bool, runtime_type: str) -> list[str]:
    pre_commands = get_pre_commands(
        os_group="linux",
        os_distro="ubuntu",
        internal=internal,
        runtime_type=runtime_type,
        codegen_type="jit",
        build_config="Release",
        v8_version="12.0.0",
        wasm_local_package_version="12.0.0-ci" if runtime_type == "wasm_coreclr" else None,
    )

    return [
        command.strip()
        for pre_command in pre_commands
        for command in pre_command.split(" && ")
        if command.strip().startswith(("sudo apt ", "sudo apt-get "))
    ]


@pytest.mark.parametrize(
    ("internal", "runtime_type", "expected_command_count"),
    [
        (True, "coreclr", 4),
        (False, "wasm", 6),
        (True, "wasm", 10),
        (False, "wasm_coreclr", 6),
    ],
)
def test_all_generated_apt_commands_use_lock_timeout(
    internal: bool, runtime_type: str, expected_command_count: int
):
    apt_commands = get_generated_apt_commands(
        internal=internal, runtime_type=runtime_type
    )

    assert len(apt_commands) == expected_command_count
    assert all(
        f" {APT_LOCK_TIMEOUT_OPTION} " in command for command in apt_commands
    )


def test_generated_prerequisites_do_not_poll_dpkg_lock():
    pre_commands = get_pre_commands(
        os_group="linux",
        os_distro="ubuntu",
        internal=True,
        runtime_type="wasm",
        codegen_type="jit",
        build_config="Release",
        v8_version="12.0.0",
    )

    prerequisites = "\n".join(pre_commands)
    assert "fuser" not in prerequisites
    assert "Waiting for dpkg" not in prerequisites


@pytest.mark.parametrize("internal", [False, True])
@pytest.mark.parametrize("runtime_type", ["wasm", "wasm_coreclr"])
def test_wasm_nodesource_setup_requires_patched_node_24(internal, runtime_type):
    pre_commands = get_pre_commands(
        os_group="linux",
        os_distro="ubuntu",
        internal=internal,
        runtime_type=runtime_type,
        codegen_type="wasm",
        build_config="Release",
        v8_version="15.1.206",
        wasm_local_package_version="11.0.0-ci" if runtime_type == "wasm_coreclr" else None,
    )
    prerequisites = next(command for command in pre_commands if "export NODE_MAJOR=" in command)
    node_install = job.apt_command("install nodejs -y")
    npm_install = "npm install --prefix $HELIX_WORKITEM_ROOT jsvu -g"

    assert "export NODE_MAJOR=24 && " in prerequisites
    assert "https://deb.nodesource.com/node_$NODE_MAJOR.x nodistro main" in prerequisites
    assert prerequisites.index(node_install) < prerequisites.index("node -e ") < prerequisites.index(npm_install)
    assert "Node.js >= 24.22.1 in the 24.x line is required" in prerequisites
    # Helix rewrites '\' to '/' in Unix pre-commands, which corrupted the Node check regex.
    assert "\\" not in prerequisites
    assert f"{npm_install} && $HELIX_WORKITEM_ROOT/bin/jsvu --os=linux64 v8@15.1.206" in prerequisites
    assert "export V8_ENGINE_PATH=~/.jsvu/bin/v8-15.1.206" in prerequisites
    assert "${V8_ENGINE_PATH} -e 'console.log(`V8 version: ${this.version()}`)'" in prerequisites
    assert prerequisites.endswith(" || export PERF_PREREQS_INSTALL_FAILED=1")


@pytest.mark.parametrize("runtime_type", ["wasm", "wasm_coreclr"])
def test_wasm_node_upgrade_preserves_azurelinux_setup(runtime_type):
    pre_commands = get_pre_commands(
        os_group="linux",
        os_distro="azurelinux",
        internal=False,
        runtime_type=runtime_type,
        codegen_type="wasm",
        build_config="Release",
        v8_version="15.1.206",
        wasm_local_package_version="11.0.0-ci" if runtime_type == "wasm_coreclr" else None,
    )
    prerequisites = "\n".join(pre_commands)

    assert "sudo tdnf -y install ca-certificates curl gnupg nodejs npm" in prerequisites
    assert "$HELIX_WORKITEM_ROOT/bin/jsvu --os=linux64 v8@15.1.206" in prerequisites
    assert "export V8_ENGINE_PATH=~/.jsvu/bin/v8-15.1.206" in prerequisites
    assert "nodesource" not in prerequisites
    assert "node -e " not in prerequisites
    assert "sudo apt" not in prerequisites


def test_linux_prerequisite_failure_remains_failed_after_health_check():
    pre_commands = get_pre_commands(
        os_group="linux",
        os_distro="ubuntu",
        internal=True,
        runtime_type="coreclr",
        codegen_type="jit",
        build_config="Release",
        v8_version="12.0.0",
    )

    health_check = next(
        command for command in pre_commands if "machine_health.py" in command
    )
    assert health_check.endswith("check || true; exit 1; fi")


@pytest.fixture
def targeting_pack_payload(tmp_path, monkeypatch):
    payload = tmp_path / "performance"
    harness = payload / "src" / "harness" / "BenchmarkDotNet.Extensions"
    harness.mkdir(parents=True)
    (harness / "BenchmarkDotNet.Extensions.csproj").write_text(
        "<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework>"
        "</PropertyGroup></Project>")
    dotnet_root = payload / "tools" / "dotnet" / "x64"
    sdk_path = dotnet_root / "sdk" / "12.0.100"
    sdk_path.mkdir(parents=True)
    bundled_versions = ET.Element("Project")
    items = ET.SubElement(bundled_versions, "ItemGroup")
    for framework in ("net10.0", "net11.0", "net12.0"):
        for package in job.TARGETING_PACK_COMPONENTS:
            ET.SubElement(items, "KnownFrameworkReference", {
                "Include": package.removesuffix(".Ref"),
                "TargetFramework": framework,
                "TargetingPackName": package,
                "TargetingPackVersion": "10.0.33",
            })
    ET.ElementTree(bundled_versions).write(
        sdk_path / "Microsoft.NETCoreSdk.BundledVersions.props")
    monkeypatch.setattr(job.dotnet, "get_base_path", Mock(return_value=str(sdk_path)))

    versions = {
        "net10.0": {
            "Microsoft.NETCore.App.Ref": "10.0.32",
            "Microsoft.AspNetCore.App.Ref": "10.0.31",
            "Microsoft.WindowsDesktop.App.Ref": "10.0.30",
        },
        "net11.0": {
            "Microsoft.NETCore.App.Ref": "11.0.21",
            "Microsoft.AspNetCore.App.Ref": "11.0.20",
            "Microsoft.WindowsDesktop.App.Ref": "11.0.19",
        },
    }

    def release_metadata(url, **kwargs):
        channel = url.split("/")[-2]
        components = {
            job.TARGETING_PACK_COMPONENTS[package]: {"version": version}
            for package, version in versions[f"net{channel}"].items()
        }
        return io.BytesIO(json.dumps({
            "channel-version": channel,
            "support-phase": "active",
            "releases": [
                {name: {"version": f"{channel}.99-preview.1"} for name in components},
                {name: {"version": f"{channel}.9"} for name in components},
                components,
            ],
        }).encode())

    requests = Mock(side_effect=release_metadata)
    monkeypatch.setattr(job.urllib.request, "urlopen", requests)
    restored_projects = []

    def restore(command, **kwargs):
        def run(cwd):
            project = ET.parse(command[2])
            restored_projects.append(project)
            sources = ET.parse(command[command.index("--configfile") + 1])
            assert sources.find("./packageSources/clear") is not None
            assert len(sources.findall("./packageSources/add")) == 1
            package_root = Path(command[command.index("--packages") + 1])
            for package in project.iter("PackageDownload"):
                for version in package.get("Version").split(";"):
                    version = version.strip("[]")
                    framework = "net" + ".".join(version.split(".")[:2])
                    reference_dir = (
                        package_root / package.get("Include").lower() / version /
                        "ref" / framework)
                    reference_dir.mkdir(parents=True)
                    (reference_dir / "Reference.dll").write_bytes(b"reference")
        return SimpleNamespace(run=run)

    commands = Mock(side_effect=restore)
    monkeypatch.setattr(job, "RunCommand", commands)

    def selected_packs(command, **kwargs):
        framework = next(
            argument.split("=", 1)[1] for argument in command
            if argument.startswith("-p:TargetFramework="))
        return json.dumps({"Items": {"TargetingPack": [
            {
                "NuGetPackageId": package,
                "NuGetPackageVersion": version,
                "PackageDirectory": str(dotnet_root / "packs" / package / version),
            }
            for package, version in versions[framework].items()
        ]}})

    selection = Mock(side_effect=selected_packs)
    monkeypatch.setattr(job, "check_output", selection)
    return SimpleNamespace(
        payload=payload, dotnet_root=dotnet_root, sdk_path=sdk_path,
        versions=versions, requests=requests, commands=commands,
        restored_projects=restored_projects, selection=selection)


def test_released_targeting_packs_use_latest_stable_component_versions(targeting_pack_payload):
    versions = job.get_released_targeting_pack_versions(
        "net10.0", set(targeting_pack_payload.versions["net10.0"]))

    assert versions == targeting_pack_payload.versions["net10.0"]


@pytest.mark.parametrize("os_group", ["windows", "linux"])
def test_downlevel_targeting_packs_are_staged_once_without_changing_current_packs(
        targeting_pack_payload, os_group):
    state = targeting_pack_payload
    current_pack = state.dotnet_root / "packs" / "Microsoft.NETCore.App.Ref" / "12.0.0"
    current_pack.mkdir(parents=True)
    (current_pack / "marker").write_text("daily")

    job.provision_downlevel_targeting_packs(
        str(state.payload), str(state.dotnet_root), "net12.0", os_group)

    expected = dict(state.versions["net10.0"])
    if os_group != "windows":
        del expected["Microsoft.WindowsDesktop.App.Ref"]
    for package, version in expected.items():
        assert (state.dotnet_root / "packs" / package / version /
                "ref" / "net10.0" / "Reference.dll").is_file()
    overrides = ET.parse(state.payload / "eng" / "DownlevelTargetingPacks.props")
    metadata = overrides.findall(".//TargetingPackVersion")
    assert len(metadata) == len(expected)
    for item in metadata:
        assert "'net10.0'" in item.get("Condition")
        assert "'net12.0'" not in item.get("Condition")
    assert {item.text for item in metadata} == set(expected.values())
    assert (current_pack / "marker").read_text() == "daily"
    assert state.requests.call_count == 1
    assert state.commands.call_count == 1


def test_multiple_downlevel_frameworks_share_one_restore(targeting_pack_payload):
    state = targeting_pack_payload

    job.provision_downlevel_targeting_packs(
        str(state.payload), str(state.dotnet_root), "net11.0", "windows")

    downloads = list(state.restored_projects[0].iter("PackageDownload"))
    assert len(downloads) == 3
    for package in downloads:
        name = package.get("Include")
        assert set(package.get("Version").split(";")) == {
            f"[{state.versions[framework][name]}]"
            for framework in ("net10.0", "net11.0")
        }
    assert state.requests.call_count == 2
    assert state.commands.call_count == 1
    assert state.selection.call_count == 2


@pytest.mark.parametrize(
    ("architecture", "stage_packs"),
    [("x64", True), ("arm64", True), ("x64", False)],
)
def test_worker_sdk_reinstall_preserves_staged_reference_packs(
        targeting_pack_payload, monkeypatch, architecture, stage_packs):
    state = targeting_pack_payload
    current_pack = state.dotnet_root / "packs" / "Microsoft.NETCore.App.Ref" / "12.0.0"
    current_pack.mkdir(parents=True)
    (current_pack / "architecture").write_text("x64")
    if stage_packs:
        job.provision_downlevel_targeting_packs(
            str(state.payload), str(state.dotnet_root), "net12.0", "windows")

    worker_sdk = state.dotnet_root.with_name(architecture)
    if worker_sdk != state.dotnet_root:
        state.dotnet_root.rename(worker_sdk)
    (worker_sdk / "producer-sdk").write_text("x64")
    monkeypatch.setattr(
        benchmarks_ci, "get_repo_root_path", lambda: str(state.payload))
    monkeypatch.setattr(
        benchmarks_ci.dotnet, "get_tools_directory", lambda: str(state.payload / "tools"))

    def install(**kwargs):
        worker_sdk.mkdir(parents=True)
        native_pack = worker_sdk / "packs" / "Microsoft.NETCore.App.Ref" / "12.0.0"
        native_pack.mkdir(parents=True)
        (native_pack / "architecture").write_text(kwargs["architecture"])
        monkeypatch.setenv("DOTNET_ROOT", str(worker_sdk))

    monkeypatch.setattr(benchmarks_ci.dotnet, "install", install)
    benchmarks_ci.init_tools(
        architecture=architecture,
        dotnet_versions=["12.0.100"],
        target_framework_monikers=["net12.0"],
        verbose=False)

    assert not (worker_sdk / "producer-sdk").exists()
    assert (worker_sdk / "packs" / "Microsoft.NETCore.App.Ref" / "12.0.0" /
            "architecture").read_text() == architecture
    for package, version in state.versions["net10.0"].items():
        reference = worker_sdk / "packs" / package / version / "ref" / "net10.0" / "Reference.dll"
        if stage_packs:
            assert reference.read_bytes() == b"reference"
        else:
            assert not reference.exists()


def test_current_framework_needs_no_downlevel_override(targeting_pack_payload, monkeypatch):
    state = targeting_pack_payload
    sdk_path = state.sdk_path.with_name("10.0.426")
    state.sdk_path.rename(sdk_path)
    monkeypatch.setattr(job.dotnet, "get_base_path", Mock(return_value=str(sdk_path)))

    job.provision_downlevel_targeting_packs(
        str(state.payload), str(state.dotnet_root), "net10.0", "windows")

    state.requests.assert_not_called()
    state.commands.assert_not_called()
    assert not (state.payload / "eng" / "DownlevelTargetingPacks.props").exists()


def test_unshipped_downlevel_framework_keeps_sdk_packs(targeting_pack_payload):
    state = targeting_pack_payload
    state.requests.side_effect = lambda *args, **kwargs: io.BytesIO(json.dumps({
        "channel-version": "10.0", "support-phase": "preview",
        "releases": [{"runtime": {"version": "10.0.0-rc.2"}}],
    }).encode())

    job.provision_downlevel_targeting_packs(
        str(state.payload), str(state.dotnet_root), "net12.0", "windows")

    state.commands.assert_not_called()
    assert not (state.payload / "eng" / "DownlevelTargetingPacks.props").exists()


def test_missing_released_component_fails_instead_of_using_daily_packs(targeting_pack_payload):
    state = targeting_pack_payload
    state.requests.side_effect = lambda *args, **kwargs: io.BytesIO(json.dumps({
        "channel-version": "10.0", "support-phase": "active",
        "releases": [{"runtime": {"version": "10.0.32"}}],
    }).encode())

    with pytest.raises(ValueError, match="No publicly released Microsoft.AspNetCore.App.Ref"):
        job.provision_downlevel_targeting_packs(
            str(state.payload), str(state.dotnet_root), "net12.0", "windows")

    state.commands.assert_not_called()


def test_missing_restored_pack_fails_before_writing_overrides(targeting_pack_payload):
    state = targeting_pack_payload
    state.commands.side_effect = None
    state.commands.return_value.run.return_value = 0

    with pytest.raises(ValueError, match="NuGet did not restore"):
        job.provision_downlevel_targeting_packs(
            str(state.payload), str(state.dotnet_root), "net12.0", "windows")

    assert not (state.payload / "eng" / "DownlevelTargetingPacks.props").exists()


@pytest.mark.parametrize("include_valid_profile", [False, True])
def test_ignored_sdk_override_fails_payload_preparation(
        targeting_pack_payload, include_valid_profile):
    state = targeting_pack_payload
    state.selection.side_effect = None
    selections = [{
        "NuGetPackageId": "Microsoft.NETCore.App.Ref",
        "NuGetPackageVersion": "10.0.33",
    }]
    if include_valid_profile:
        selections.extend({
            "NuGetPackageId": package, "NuGetPackageVersion": version,
            "PackageDirectory": str(state.dotnet_root / "packs" / package / version),
        } for package, version in state.versions["net10.0"].items())
    state.selection.return_value = json.dumps({"Items": {"TargetingPack": selections}})

    with pytest.raises(ValueError, match="did not honor.*override"):
        job.provision_downlevel_targeting_packs(
            str(state.payload), str(state.dotnet_root), "net12.0", "windows")


def test_sdk_must_locate_staged_packs(targeting_pack_payload):
    state = targeting_pack_payload
    state.selection.side_effect = None
    state.selection.return_value = json.dumps({"Items": {"TargetingPack": [
        {"NuGetPackageId": package, "NuGetPackageVersion": version}
        for package, version in state.versions["net10.0"].items()
    ]}})

    with pytest.raises(ValueError, match="could not locate staged"):
        job.provision_downlevel_targeting_packs(
            str(state.payload), str(state.dotnet_root), "net12.0", "windows")

def test_untraced_msbuild_prerequisites_do_not_modify_lttng():
    commands = get_pre_commands(
        os_group="linux", os_distro="ubuntu", internal=True, runtime_type="coreclr",
        codegen_type="jit", build_config="Release", v8_version="",
        use_legacy_trace=False)
    assert "lttng" not in "\n".join(commands)


def test_linux_collection_template_requires_explicit_boolean_equality():
    template = (
        Path(__file__).resolve().parents[2]
        / "eng" / "pipelines" / "templates" / "run-performance-job.yml"
    ).read_text(encoding="utf-8")
    assert "  msbuildCollectLinux: false" in template
    lines = template.splitlines()
    flag = next(index for index, line in enumerate(lines) if line.strip() == "- '--msbuild-collect-linux'")
    # Untyped template parameters can be strings: a bare "false" condition is truthy.
    assert lines[flag - 1].strip() == "- ${{ if eq(parameters.msbuildCollectLinux, true) }}:"


@pytest.mark.parametrize("collect_linux", [False, True])
def test_linux_collection_cli_remains_opt_in(monkeypatch, collect_linux):
    run = Mock()
    monkeypatch.setattr(job, "run_performance_job", run)
    monkeypatch.setattr(job, "setup_loggers", lambda **kwargs: None)
    arguments = [
        "run_performance_job.py", "--run-kind", "msbuild_scenarios",
        "--architecture", "x64", "--os-group", "linux",
    ]
    if collect_linux:
        arguments.append("--msbuild-collect-linux")
    assert job.main(arguments) == 0
    run.assert_called_once()
    assert run.call_args.args[0].msbuild_collect_linux is collect_linux


DAILY_SDK_COMMIT = "946e7e7c7b6d968a5a4ad8edca6cb8c4781229de"
DAILY_SDK_FEED = ("https://pkgs.dev.azure.com/dnceng/public/_packaging/"
                  "darc-pub-dotnet-dotnet-946e7e7c/nuget/v3/index.json")


@pytest.fixture
def daily_sdk(tmp_path, monkeypatch):
    def create(bundled_version, commit=DAILY_SDK_COMMIT, feed_versions=None, feed_error=None):
        sdk_path = tmp_path / "sdk" / "11.0.101"
        sdk_path.mkdir(parents=True, exist_ok=True)
        (sdk_path / "Microsoft.NETCoreSdk.BundledVersions.props").write_text(
            "<Project><PropertyGroup><BundledNETCoreAppPackageVersion>"
            f"{bundled_version}</BundledNETCoreAppPackageVersion></PropertyGroup></Project>")
        (sdk_path / ".version").write_text(f"{commit}\n11.0.101\nlinux-x64\n")
        monkeypatch.setattr(job.dotnet, "get_base_path", Mock(return_value=str(sdk_path)))
        urlopen = Mock(side_effect=feed_error) if feed_error else Mock(
            return_value=io.BytesIO(json.dumps({"versions": feed_versions or []}).encode()))
        monkeypatch.setattr(job.urllib.request, "urlopen", urlopen)
        return urlopen
    return create


def test_daily_servicing_sdk_uses_its_vmr_build_feed(tmp_path, daily_sdk):
    urlopen = daily_sdk("11.0.1", feed_versions=["11.0.1"])

    assert job.get_daily_sdk_build_feed(str(tmp_path), str(tmp_path)) == DAILY_SDK_FEED
    assert urlopen.call_args.args[0] == DAILY_SDK_FEED.replace(
        "/index.json", "/flat2/microsoft.netcore.app.runtime.linux-x64/index.json")


@pytest.mark.parametrize(("bundled", "commit", "feed_versions", "feed_error"), [
    ("12.0.0-alpha.1.26561.116", DAILY_SDK_COMMIT, ["12.0.0-alpha.1.26561.116"], None),
    ("11.0.1", "not-a-commit", ["11.0.1"], None),
    ("11.0.1", DAILY_SDK_COMMIT, ["11.0.0"], None),
    ("10.0.7", DAILY_SDK_COMMIT, None, job.urllib.error.HTTPError(
        DAILY_SDK_FEED, 404, "Not Found", None, None)),
])
def test_sdks_without_matching_public_build_feed_add_no_source(
        tmp_path, daily_sdk, bundled, commit, feed_versions, feed_error):
    daily_sdk(bundled, commit=commit, feed_versions=feed_versions, feed_error=feed_error)

    assert job.get_daily_sdk_build_feed(str(tmp_path), str(tmp_path)) is None


def test_build_feed_is_added_once_to_payload_nuget_config(tmp_path):
    config_path = tmp_path / "NuGet.config"
    config_path.write_text((Path(__file__).resolve().parents[2] / "NuGet.config").read_text())

    job.add_package_source(str(config_path), "daily-sdk-build", DAILY_SDK_FEED)
    job.add_package_source(str(config_path), "daily-sdk-build", DAILY_SDK_FEED)

    sources = ET.parse(config_path).find("packageSources")
    assert sources[0].tag == "clear"
    assert sources[1].attrib == {"key": "daily-sdk-build", "value": DAILY_SDK_FEED}
    assert [source.get("value") for source in sources].count(DAILY_SDK_FEED) == 1