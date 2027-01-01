#!/usr/bin/env python3

"""
Contains the functionality around DotNet Cli.
"""

import re
import json
import datetime
import platform as platform_module
import shutil
import tempfile
import xml.etree.ElementTree as ET
from argparse import ArgumentParser, ArgumentTypeError
from glob import iglob
from logging import getLogger
from os import chmod, environ, listdir, makedirs, path, pathsep, system
from re import search, MULTILINE
from shutil import rmtree
from stat import S_IRWXU
from subprocess import CalledProcessError, check_output
from sys import argv, platform
from typing import Any, NamedTuple, Optional
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import urlopen
from time import sleep

from channel_map import ChannelMap
from performance.common import get_machine_architecture
from performance.common import get_repo_root_path
from performance.common import get_tools_directory
from performance.common import push_dir
from performance.common import RunCommand
from performance.common import validate_supported_runtime
from performance.logger import setup_loggers
from performance.tracer import setup_tracing, get_tracer

setup_tracing()
tracer = get_tracer()

DOTNET_SOURCE_MANIFEST_URL = "https://raw.githubusercontent.com/dotnet/dotnet/{commit}/src/source-manifest.json"

@tracer.start_as_current_span(name="info")
def info(verbose: bool) -> None:
    """
    Executes `dotnet --info` in order to get the .NET Core information from the
    dotnet executable.
    """
    cmdline = ['dotnet', '--info']
    RunCommand(cmdline, verbose=verbose).run()

@tracer.start_as_current_span(name="exec")
def exec(asm_path: str, success_exit_codes: list[int], verbose: bool, *args: str) -> int:
    """
    Executes `dotnet exec` which can be used to execute assemblies
    """
    asm_path=path.abspath(asm_path)
    working_dir=path.dirname(asm_path)
    if not path.exists(asm_path):
        raise ArgumentTypeError('Cannot find assembly {} to exec'.format(asm_path))

    cmdline = ['dotnet', 'exec', path.basename(asm_path)]
    cmdline += list(args)
    return RunCommand(cmdline, success_exit_codes, verbose=verbose).run(working_dir)

def __log_script_header(message: str):
    message_length = len(message)
    getLogger().info('-' * message_length)
    getLogger().info(message)
    getLogger().info('-' * message_length)


CSharpProjFile = NamedTuple('CSharpProjFile', [('file_name', str), ('working_directory', str)])
WasmPackage = NamedTuple('WasmPackage', [('package_id', str), ('version', str)])
WasmWorkloadCohort = NamedTuple(
    'WasmWorkloadCohort',
    [('sdk_version', str),
     ('product_version', str),
     ('host_rid', str),
     ('workload_id', str),
     ('packages', tuple[WasmPackage, ...])])

@tracer.start_as_current_span("get_target_framework_moniker")
def get_target_framework_moniker(framework: str) -> str:
    '''
    Translates framework name to target framework moniker (TFM)
    To run NativeAOT benchmarks we need to run the host BDN process as latest
    .NET the host process will build and run AOT benchmarks
    '''
    if framework == 'nativeaot10.0':
        return 'net10.0'
    if framework == 'nativeaot11.0':
        return 'net11.0'
    else:
        return framework

@tracer.start_as_current_span("get_supported_frameworks")
def get_target_framework_monikers(frameworks: list[str]) -> list[str]:
    '''
    Translates framework names to target framework monikers (TFM)
    Required to run AOT benchmarks where the host process must be .NET
    , not NativeAOT.
    '''
    monikers = [
        get_target_framework_moniker(framework)
        for framework in frameworks
    ]

    # ['net10.0', 'nativeaot10.0'] should become ['net10.0']
    return list(set(monikers))


def get_host_rid(
        architecture: str,
        system: Optional[str] = None,
        libc: Optional[str] = None) -> str:
    system = system or platform_module.system()
    normalized_system = system.casefold()

    if normalized_system == 'darwin':
        os_rid = 'osx'
    elif normalized_system == 'windows':
        os_rid = 'win'
    elif normalized_system == 'linux':
        if libc is None:
            libc_name = platform_module.libc_ver()[0]
            is_musl = (
                libc_name.casefold() == 'musl'
                or path.isfile('/etc/alpine-release')
                or any(iglob('/lib/ld-musl-*.so.1')))
        else:
            is_musl = libc.casefold() == 'musl'
        os_rid = 'linux-musl' if is_musl else 'linux'
    else:
        raise ValueError(f'Unsupported host operating system for Crossgen2: {system}')

    return f'{os_rid}-{architecture}'


def get_wasm_workload_cohort(
        dotnet_root: str,
        sdk_version: str,
        target_framework: str,
        host_rid: str) -> WasmWorkloadCohort:
    sdk_major_match = re.match(r'^(\d+)\.', sdk_version)
    framework_major_match = re.match(r'^net(\d+)\.0$', target_framework)
    if not sdk_major_match or not framework_major_match:
        raise ValueError(
            f'Cannot determine a coherent WASM cohort for SDK {sdk_version} and {target_framework}')
    if sdk_major_match.group(1) != framework_major_match.group(1):
        raise ValueError(
            f'WASM workload acquisition requires the SDK and target framework to have the same '
            f'major version, but got SDK {sdk_version} and {target_framework}')

    bundled_versions_path = path.join(
        dotnet_root, 'sdk', sdk_version, 'Microsoft.NETCoreSdk.BundledVersions.props')
    if not path.isfile(bundled_versions_path):
        raise ValueError(
            f'Cannot find SDK bundled product versions at {bundled_versions_path}')

    root = ET.parse(bundled_versions_path).getroot()

    def find_item(name: str, include: str) -> ET.Element:
        for item in root.iter(name):
            if (item.get('Include') == include
                    and item.get('TargetFramework') == target_framework):
                return item
        raise ValueError(
            f'SDK {sdk_version} does not define {name} {include} for {target_framework}')

    framework_reference = find_item('KnownFrameworkReference', 'Microsoft.NETCore.App')
    runtime_rids = framework_reference.get('RuntimePackRuntimeIdentifiers', '').split(';')
    if 'browser-wasm' not in runtime_rids:
        raise ValueError(
            f'SDK {sdk_version} does not provide a browser-wasm CoreCLR runtime pack')

    crossgen = find_item('KnownCrossgen2Pack', 'Microsoft.NETCore.App.Crossgen2')
    crossgen_rids = set(
        crossgen.get('Crossgen2PortableRuntimeIdentifiers', '').split(';')
        + crossgen.get('Crossgen2RuntimeIdentifiers', '').split(';'))
    if host_rid not in crossgen_rids:
        raise ValueError(
            f'SDK {sdk_version} does not provide a Crossgen2 pack for host RID {host_rid}')

    illink = find_item('KnownILLinkPack', 'Microsoft.NET.ILLink.Tasks')
    webassembly = find_item(
        'KnownWebAssemblySdkPack', 'Microsoft.NET.Sdk.WebAssembly.Pack')
    package_versions = {
        'Microsoft.NETCore.App.Runtime.browser-wasm':
            framework_reference.get('DefaultRuntimeFrameworkVersion'),
        framework_reference.get('TargetingPackName', 'Microsoft.NETCore.App.Ref'):
            framework_reference.get('TargetingPackVersion'),
        'Microsoft.NET.Sdk.WebAssembly.Pack':
            webassembly.get('WebAssemblySdkPackVersion'),
        f'Microsoft.NETCore.App.Crossgen2.{host_rid}':
            crossgen.get('Crossgen2PackVersion'),
        'Microsoft.NET.ILLink.Tasks':
            illink.get('ILLinkPackVersion'),
    }

    missing_versions = [
        package_id for package_id, version in package_versions.items() if not version
    ]
    if missing_versions:
        raise ValueError(
            f'SDK {sdk_version} has no version for required WASM packages: '
            f'{", ".join(missing_versions)}')

    versions = set(package_versions.values())
    if len(versions) != 1:
        formatted_versions = ', '.join(
            f'{package_id}={version}' for package_id, version in package_versions.items())
        raise ValueError(
            f'SDK {sdk_version} does not define one coherent CoreCLR browser-WASM '
            f'package version: {formatted_versions}')

    product_version = next(iter(versions))
    return WasmWorkloadCohort(
        sdk_version=sdk_version,
        product_version=product_version,
        host_rid=host_rid,
        workload_id='wasm-tools',
        packages=tuple(
            WasmPackage(package_id, version)
            for package_id, version in package_versions.items()))


def get_wasm_workload_commands(
        dotnet_executable: str,
        cohort: WasmWorkloadCohort,
        config_file: str,
        restore_project: str,
        package_root: str) -> list[list[str]]:
    return [
        [
            dotnet_executable,
            'restore',
            restore_project,
            '--packages',
            package_root,
            '--configfile',
            config_file,
            '--no-http-cache',
        ],
        [
            dotnet_executable,
            'workload',
            'install',
            cohort.workload_id,
            '--skip-manifest-update',
            '--configfile',
            config_file,
            '--no-cache',
        ],
    ]


def install_wasm_workload(
        architecture: str,
        target_framework_monikers: list[str],
        package_source: str,
        sdk_versions: list[str],
        verbose: bool) -> WasmWorkloadCohort:
    if len(target_framework_monikers) != 1:
        raise ValueError(
            '--wasm-workload-source requires exactly one target framework')
    if len(sdk_versions) > 1:
        raise ValueError(
            '--wasm-workload-source supports at most one SDK version')

    dotnet_root = environ.get('DOTNET_ROOT')
    if not dotnet_root:
        raise ValueError('DOTNET_ROOT is not configured')
    dotnet_executable = path.join(
        dotnet_root, 'dotnet.exe' if platform == 'win32' else 'dotnet')

    if sdk_versions:
        sdk_version = sdk_versions[0]
    else:
        sdk_version = check_output(
            [dotnet_executable, '--version'],
            cwd=dotnet_root,
            text=True).strip()

    host_rid = get_host_rid(architecture)
    cohort = get_wasm_workload_cohort(
        dotnet_root,
        sdk_version,
        target_framework_monikers[0],
        host_rid)

    parsed_source = urlparse(package_source)
    if parsed_source.scheme not in ('http', 'https', 'file'):
        package_source = path.abspath(package_source)
        if not path.isdir(package_source):
            raise ValueError(
                f'WASM workload package source does not exist: {package_source}')

        available_packages = {
            path.basename(package).casefold()
            for package in iglob(
                path.join(package_source, '**', '*.nupkg'),
                recursive=True)
        }
        missing_packages = [
            f'{package.package_id}.{package.version}.nupkg'
            for package in cohort.packages
            if f'{package.package_id}.{package.version}.nupkg'.casefold()
            not in available_packages
        ]
        if missing_packages:
            raise ValueError(
                f'WASM workload source {package_source} is missing required coherent '
                f'cohort packages: {", ".join(missing_packages)}')

    with tempfile.TemporaryDirectory(prefix='perflab-wasm-workload-') as temp_dir:
        config_path = path.join(temp_dir, 'NuGet.Config')
        config_root = ET.Element('configuration')
        package_sources = ET.SubElement(config_root, 'packageSources')
        ET.SubElement(package_sources, 'clear')
        ET.SubElement(
            package_sources,
            'add',
            {'key': 'wasm-cohort', 'value': package_source})
        ET.ElementTree(config_root).write(
            config_path, encoding='utf-8', xml_declaration=True)

        global_json_path = path.join(temp_dir, 'global.json')
        with open(global_json_path, 'w', encoding='utf-8') as global_json:
            json.dump({
                'sdk': {
                    'version': sdk_version,
                    'rollForward': 'disable',
                    'allowPrerelease': True,
                }
            }, global_json)

        restore_project_path = path.join(temp_dir, 'WasmCohort.csproj')
        project = ET.Element('Project', {'Sdk': 'Microsoft.NET.Sdk'})
        properties = ET.SubElement(project, 'PropertyGroup')
        ET.SubElement(properties, 'TargetFramework').text = target_framework_monikers[0]
        ET.SubElement(properties, 'RestoreProjectStyle').text = 'PackageReference'
        package_downloads = ET.SubElement(project, 'ItemGroup')
        for package in cohort.packages:
            ET.SubElement(
                package_downloads,
                'PackageDownload',
                {
                    'Include': package.package_id,
                    'Version': f'[{package.version}]',
                })
        ET.ElementTree(project).write(
            restore_project_path, encoding='utf-8', xml_declaration=True)

        package_root = path.join(temp_dir, 'packages')
        commands = get_wasm_workload_commands(
            dotnet_executable,
            cohort,
            config_path,
            restore_project_path,
            package_root)
        try:
            for command in commands:
                RunCommand(command, verbose=verbose).run(temp_dir)
        except CalledProcessError as error:
            raise ValueError(
                f'Failed to install the exact CoreCLR browser-WASM cohort '
                f'{cohort.product_version} from {package_source}') from error

        for package in cohort.packages:
            restored_package = path.join(
                package_root,
                package.package_id.casefold(),
                package.version.casefold())
            if not path.isdir(restored_package):
                raise ValueError(
                    f'NuGet did not restore {package.package_id} {package.version} '
                    f'from {package_source}')
            installed_package = path.join(
                dotnet_root, 'packs', package.package_id, package.version)
            shutil.copytree(restored_package, installed_package, dirs_exist_ok=True)

    missing_installed_packs = [
        f'{package.package_id}/{package.version}'
        for package in cohort.packages
        if not path.isdir(path.join(
            dotnet_root, 'packs', package.package_id, package.version))
    ]
    if missing_installed_packs:
        raise ValueError(
            f'CoreCLR browser-WASM workload installation is incomplete: '
            f'{", ".join(missing_installed_packs)}')

    getLogger().info(
        'Installed coherent CoreCLR browser-WASM cohort %s for %s',
        cohort.product_version,
        cohort.host_rid)
    return cohort

_VERSION_RE = re.compile(r'^\d+\.\d+\.\d+')
def version_type(value: str) -> str:
    if not _VERSION_RE.search(value):
        raise ArgumentTypeError(f'Version "{value}" is in the wrong format')
    return value


class CompilationAction:
    '''
    Tiered: (Default)

    NoTiering: Tiering is disabled, but R2R code is not disabled.
        This includes R2R code, useful for comparison against Tiered and
        FullyJittedNoTiering for changes to R2R code or tiering.

    Default: Don't set any environment variables. Use what the compiler views
        as the default.

    FullyJittedNoTiering: Tiering and R2R are disabled.
        This is JIT-only, useful for comparison against Tiered and NoTiering
        for changes to R2R code or tiering.

    MinOpt:
        Uses minopt-JIT for methods that do not have pregenerated code, useful
        for startup time comparisons in scenario benchmarks that include a
        startup time measurement (probably not for microbenchmarks), probably
        not useful for a PR.

    For PRs it is recommended to kick off a Tiered run, and being able to
    manually kick-off NoTiering and FullyJittedNoTiering modes when needed.
    '''
    # TODO: Would 'Default' make sense for .NET Framework / NativeAOT / Mono?
    # TODO: Should only be required for benchmark execution under certain tools

    TIERED = 'Tiered'
    NO_TIERING = 'NoTiering'
    DEFAULT = 'Default'
    FULLY_JITTED_NO_TIERING = 'FullyJittedNoTiering'
    MIN_OPT = 'MinOpt'

    @staticmethod
    @tracer.start_as_current_span("compilationaction_set_mode")
    def __set_mode(mode: str) -> None:
        # Remove potentially set environments.
        COMPLUS_ENVIRONMENTS = [
            'COMPlus_JITMinOpts',
            'COMPlus_ReadyToRun',
            'COMPlus_TieredCompilation',
            'COMPlus_ZapDisable',
        ]
        for complus_environment in COMPLUS_ENVIRONMENTS:
            if complus_environment in environ:
                environ.pop(complus_environment)

        # Configure .NET Runtime
        if mode == CompilationAction.TIERED:
            environ['COMPlus_TieredCompilation'] = '1'
        elif mode == CompilationAction.NO_TIERING:
            environ['COMPlus_TieredCompilation'] = '0'
        elif mode == CompilationAction.FULLY_JITTED_NO_TIERING:
            environ['COMPlus_ReadyToRun'] = '0'
            environ['COMPlus_TieredCompilation'] = '0'
            environ['COMPlus_ZapDisable'] = '1'
        elif mode == CompilationAction.MIN_OPT:
            environ['COMPlus_JITMinOpts'] = '1'
            environ['COMPlus_TieredCompilation'] = '0'
        elif mode != CompilationAction.DEFAULT:
            raise ArgumentTypeError('Unknown mode: {}'.format(mode))

    @staticmethod
    @tracer.start_as_current_span("compilationaction_validate")
    def validate(usr_mode: str) -> str:
        '''Validate user input.'''
        requested_mode = None
        for mode in CompilationAction.modes():
            if usr_mode.casefold() == mode.casefold():
                requested_mode = mode
                break
        if not requested_mode:
            raise ArgumentTypeError('Unknown mode: {}'.format(usr_mode))
        CompilationAction.__set_mode(requested_mode)
        return requested_mode

    @staticmethod
    @tracer.start_as_current_span("compilationaction_modes")
    def modes() -> list[str]:
        '''Available .NET Performance modes.'''
        return [
            CompilationAction.DEFAULT,
            CompilationAction.TIERED,
            CompilationAction.NO_TIERING,
            CompilationAction.FULLY_JITTED_NO_TIERING,
            CompilationAction.MIN_OPT
        ]

    @staticmethod
    @tracer.start_as_current_span("compilationaction_noenv")
    def noenv() -> str:
        '''Default .NET performance mode.'''
        return CompilationAction.modes()[0]  # No environment set

    @staticmethod
    @tracer.start_as_current_span("compilationaction_help_text")
    def help_text() -> str:
        '''Gets the help string describing the different compilation modes.'''
        return '''Different compilation modes that can be set to change the
        .NET compilation behavior. The default configurations have changed between
        releases of .NET. These flags enable ensuring consistency when running
        more than one runtime. The different modes are: {}: no
        environment variables are set; {}: tiering is enabled.
        {}: tiering is disabled, but includes R2R code, and it is useful for
        comparison against Tiered; {}: This is JIT-only, useful for comparison
        against Tiered and NoTier for changes to R2R code or tiering; {}: uses
        minopt-JIT for methods that do not have pregenerated code, and useful
        for startup time comparisons in scenario benchmarks that include a
        startup time measurement (probably not for microbenchmarks), probably
        not useful for a PR.'''.format(
            CompilationAction.DEFAULT,
            CompilationAction.TIERED,
            CompilationAction.NO_TIERING,
            CompilationAction.FULLY_JITTED_NO_TIERING,
            CompilationAction.MIN_OPT
        )


class CSharpProject:
    '''
    This is a class wrapper around the `dotnet` command line interface.
    Remark: It assumes dotnet is already in the PATH.
    '''

    def __init__(self, project: CSharpProjFile, bin_directory: str):
        if not project.file_name:
            raise TypeError('C# file name cannot be null.')
        if not project.working_directory:
            raise TypeError('C# working directory cannot be null.')
        if not bin_directory:
            raise TypeError('bin folder cannot be null.')

        # Mixed symlink and physical paths can drop transitive references during restore.
        self.__csproj_file = path.realpath(project.file_name)
        self.__working_directory = path.realpath(project.working_directory)
        self.__bin_directory = bin_directory

        if not path.isdir(self.__working_directory):
            raise ValueError(
                'Specified working directory: {}, does not exist.'.format(
                    self.__working_directory
                )
            )
        if not path.isfile(self.__csproj_file):
            raise ValueError(
                'Specified project file: {}, does not exist.'.format(
                    self.__csproj_file
                )
            )

    @property
    def working_directory(self) -> str:
        '''Gets the working directory for the dotnet process to be started.'''
        return self.__working_directory

    @property
    def csproj_file(self) -> str:
        '''Gets the project file to run the dotnet cli against.'''
        return self.__csproj_file

    @property
    def project_name(self) -> str:
        '''Gets the project name.'''
        return path.splitext(path.basename(self.__csproj_file))[0]

    @property
    def bin_path(self) -> str:
        '''Gets the directory in which the built binaries will be placed.'''
        return self.__bin_directory

    @tracer.start_as_current_span("csharpproject_restore")
    def restore(self, 
                packages_path: str, 
                verbose: bool,
                runtime_identifier: Optional[str] = None,
                args: Optional[list[str]] = None) -> None:
        '''
        Calls dotnet to restore the dependencies and tools of the specified
        project.

        Keyword arguments:
            packages_path -- The directory to restore packages to.
        MSBuild arguments used to avoid "process cannot access the file":
            /p:UseSharedCompilation=false -- disable shared compilation
            /p:BuildInParallel=false -- disable parallel builds
            /m:1 -- don't spawn more than a single process
        '''
        if not packages_path:
            raise TypeError('Unspecified packages directory.')
        cmdline = [
            'dotnet', 'restore',
            self.csproj_file,
            '--packages', packages_path,
            '/p:UseSharedCompilation=false', '/p:BuildInParallel=false', '/m:1',
        ]

        if runtime_identifier:
            cmdline += ['--runtime', runtime_identifier]

        if args:
            cmdline = cmdline + args

        RunCommand(cmdline, verbose=verbose, retry=1).run(
            self.working_directory)

    @tracer.start_as_current_span("csharpproject_build")
    def build(self,
              configuration: str,
              verbose: bool,
              packages_path: str,
              target_framework_monikers: Optional[list[str]] = None,
              output_to_bindir: bool = False,
              runtime_identifier: Optional[str] = None,
              args: Optional[list[str]] = None) -> None:
        '''Calls dotnet to build the specified project.'''
        if not target_framework_monikers:  # Build all supported frameworks.
            cmdline = [
                'dotnet', 'build',
                self.csproj_file,
                '--configuration', configuration,
                '--no-restore',
                "/p:NuGetPackageRoot={}".format(packages_path),
                "/p:RestorePackagesPath={}".format(packages_path),
                '/p:UseSharedCompilation=false', '/p:BuildInParallel=false', '/m:1',
            ]

            if output_to_bindir:
                cmdline += self.__get_output_build_arg(self.__bin_directory)
            
            if runtime_identifier:
                cmdline = cmdline + ['--runtime', runtime_identifier]
            
            if args:
                cmdline = cmdline + args
            
            RunCommand(cmdline, verbose=verbose).run(
                self.working_directory)

        else:  # Only build specified frameworks
            for target_framework_moniker in target_framework_monikers:
                cmdline = [
                    'dotnet', 'build',
                    self.csproj_file,
                    '--configuration', configuration,
                    '--framework', target_framework_moniker,
                    '--no-restore',
                    "/p:NuGetPackageRoot={}".format(packages_path),
                    "/p:RestorePackagesPath={}".format(packages_path),
                    '/p:UseSharedCompilation=false', '/p:BuildInParallel=false', '/m:1',
                ]

                if output_to_bindir:
                    cmdline += self.__get_output_build_arg(self.__bin_directory)

                if runtime_identifier:
                    cmdline = cmdline + ['--runtime', runtime_identifier]

                if args:
                    cmdline = cmdline + args
                
                RunCommand(cmdline, verbose=verbose).run(
                    self.working_directory)
    @staticmethod
    @tracer.start_as_current_span("csharpproject_new")
    def new(template: str,
            output_dir: str,
            bin_dir: str,
            verbose: bool,
            working_directory: str,
            force: bool = False,
            exename: Optional[str] = None,
            language: Optional[str] = None,
            no_https: bool = False,
            no_restore: bool = True,
            extra_args: Optional[list[str]] = None
            ):
        '''
        Creates a new project with the specified template
        '''
        cmdline = [
            'dotnet', 'new',
            template,
            '--output', output_dir
        ]
        if no_restore:
            cmdline += ['--no-restore']

        if force:
            cmdline += ['--force']
        
        if exename:
            cmdline += ['--name', exename]

        if language:
            cmdline += ['--language', language]

        if no_https:
            cmdline += ['--no-https']

        if extra_args:
            cmdline += extra_args

        RunCommand(cmdline, verbose=verbose).run(
            working_directory
        )
        # the file could be any project type. let's guess.
        project_type = 'csproj'
        if language == 'vb':
            project_type = 'vbproj'

        return CSharpProject(CSharpProjFile(path.join(output_dir, '%s.%s' % (exename or output_dir, project_type)),
                                            working_directory),
                             bin_dir)

    @tracer.start_as_current_span("csharpproject_publish")
    def publish(self,
                configuration: str,
                output_dir: str,
                verbose: bool,
                packages_path: str,
                target_framework_moniker: Optional[str] = None,
                runtime_identifier: Optional[str] = None,
                msbuildprops: Optional[list[str]] = None,
                *args: str
                ) -> None:
        '''
        Invokes publish on the specified project
        '''
        cmdline = [
            'dotnet', 'publish',
            self.csproj_file,
            '--configuration', configuration,
            "/p:NuGetPackageRoot={}".format(packages_path),
            "/p:RestorePackagesPath={}".format(packages_path),
            '/p:UseSharedCompilation=false', '/p:BuildInParallel=false', '/m:1'
        ]
        cmdline += self.__get_output_build_arg(output_dir)
        if runtime_identifier:
            cmdline += ['--runtime', runtime_identifier]

        if target_framework_moniker:
            cmdline += ['--framework', target_framework_moniker]

        if msbuildprops:
            cmdline = cmdline + msbuildprops

        if args:
            cmdline = cmdline + list(args)

        RunCommand(cmdline, verbose=verbose).run(
            self.working_directory
        )

    def __get_output_build_arg(self, outdir: str) -> list[str]:
        # dotnet build/publish does not support `--output` with sln files
        if path.splitext(self.csproj_file)[1] == '.sln':
            outdir = outdir if path.isabs(outdir) else path.abspath(outdir)
            return ['/p:PublishDir=' + outdir]
        else:
            return ['--output', outdir]

    @staticmethod
    def __print_complus_environment() -> None:
        getLogger().info('-' * 50)
        getLogger().info('Dumping COMPlus/DOTNET environment:')
        COMPLUS_PREFIX = 'COMPlus'
        DOTNET_PREFIX = 'DOTNET'
        implementationDetails = [ 'DOTNET_CLI_TELEMETRY_OPTOUT', 'DOTNET_MULTILEVEL_LOOKUP', 'DOTNET_ROOT' ]
        for env in environ:
            if env[:len(COMPLUS_PREFIX)].lower() == COMPLUS_PREFIX.lower() or env[:len(DOTNET_PREFIX)].lower() == DOTNET_PREFIX.lower():
                if not (env.upper() in implementationDetails):
                    getLogger().info('  "%s=%s"', env, environ[env])
        getLogger().info('-' * 50)

    @tracer.start_as_current_span("csharpproject_run")
    def run(self,
            configuration: str,
            target_framework_moniker: str,
            success_exit_codes: list[int],
            verbose: bool,
            *args: str) -> int:
        '''
        Calls dotnet to run a .NET project output.
        '''
        CSharpProject.__print_complus_environment()
        cmdline = [
            'dotnet', 'run',
            '--project', self.csproj_file,
            '--configuration', configuration,
            '--framework', target_framework_moniker,
            '--no-restore', '--no-build',
        ]

        if args:
            cmdline = cmdline + list(args)
        return RunCommand(cmdline, success_exit_codes, verbose=verbose).run(
            self.working_directory)


FrameworkVersion = NamedTuple('FrameworkVersion', [('major', int), ('minor', int)])
@tracer.start_as_current_span("dotnet_get_framework_version")
def get_framework_version(framework: str) -> FrameworkVersion:
    groups = search(r".*?(\d+)\.(\d+)$", framework)
    if not groups:
        raise ValueError("Unknown target framework: {}".format(framework))

    version = FrameworkVersion(int(groups.group(1)), int(groups.group(2)))

    return version

@tracer.start_as_current_span("dotnet_get_base_path")
def get_base_path(dotnet_path: Optional[str] = None) -> str:
    """Gets the dotnet Host version from the `dotnet --info` command."""
    if not dotnet_path:
        dotnet_path = 'dotnet'

    output = check_output([dotnet_path, '--info'])

    groups = None
    for line in output.splitlines():
        decoded_line = line.decode('utf-8')

        # The .NET Command Line Tools `--info` had a different output in 2.0
        # This line seems commons in all Cli, so we can use the base path to
        # get information about the .NET SDK/Runtime
        groups = search(r"^ +Base Path\: +(.+)$", decoded_line)
        if groups:
            break

    if not groups:
        raise RuntimeError(
            'Did not find "Base Path:" entry on the `dotnet --info` command'
        )

    return groups.group(1)

def get_sdk_path(dotnet_path: Optional[str] = None) -> str:
    base_path = get_base_path(dotnet_path)
    sdk_path = path.abspath(path.join(base_path, '..'))
    return sdk_path

def get_dotnet_path() -> str:
    base_path = get_base_path(None)
    dotnet_path = path.abspath(path.join(base_path, '..', '..'))
    return dotnet_path

@tracer.start_as_current_span("dotnet_get_dotnet_version_from_path")
def get_dotnet_version_from_path(
        framework: str,
        dotnet_path: Optional[str] = None,
        sdk_path: Optional[str] = None) -> str:
    version = get_framework_version(framework)

    sdk_path = get_sdk_path(dotnet_path) if sdk_path is None else sdk_path

    sdks = [
        d for d in listdir(sdk_path) if path.isdir(path.join(sdk_path, d))
    ]
    sdks.sort(reverse=True)

    # Determine the SDK being used.
    # Attempt 1: Try to use exact match.
    sdk = next((f for f in sdks if f.startswith(
        "{}.{}".format(version.major, version.minor))), None)
    if not sdk:
        # Attempt 2: Increase the minor version by 1 and retry.
        sdk = next((f for f in sdks if f.startswith(
            "{}.{}".format(version.major, version.minor + 1))), None)
    if not sdk:
        # Attempt 3: Try to use SDK with major version + 1 (e.g., net10.0 -> SDK 11.0).
        sdk = next((f for f in sdks if f.startswith(
            "{}.{}".format(version.major + 1, version.minor))), None)
    if not sdk:
        sdk = next((f for f in sdks if f.startswith(
            "{}.{}".format('6', '0'))), None)
    if not sdk:
        raise RuntimeError(
            f"Unable to determine the .NET SDK used for {framework}. "
            f"SDKs found in {sdk_path}: {sdks}. Major version: {version.major}"
        )

    return sdk

@tracer.start_as_current_span("dotnet_get_dotnet_version_precise")
def get_dotnet_version_precise(
        framework: str,
        dotnet_path: Optional[str] = None,
        sdk: Optional[str] = None) -> str:
    sdk_path = get_sdk_path(dotnet_path)
    if sdk is None:
        sdk = get_dotnet_version_from_path(framework, dotnet_path, sdk_path)

    # Use the precise version if it exists. https://learn.microsoft.com/en-us/dotnet/core/compatibility/sdk/6.0/version-file-entries
    with open(path.join(sdk_path, sdk, '.version')) as sdk_version_file:
        return sdk_version_file.readlines()[3].strip()

@tracer.start_as_current_span("dotnet_get_dotnet_sdk")
def get_dotnet_sdk(
        framework: str,
        dotnet_path: Optional[str] = None,
        sdk: Optional[str] = None) -> str:
    sdk_path = get_sdk_path(dotnet_path)
    sdk = get_dotnet_version_from_path(framework, dotnet_path,
                             sdk_path) if sdk is None else sdk

    with open(path.join(sdk_path, sdk, '.version')) as sdk_version_file:
        return sdk_version_file.readline().strip()

def get_runtime_commit_hash(dotnet_commit_hash: str) -> str:
    source_manifest_url = DOTNET_SOURCE_MANIFEST_URL.format(commit=dotnet_commit_hash)
    with urlopen(source_manifest_url, timeout=60) as response:
        source_manifest = json.load(response)

    if not isinstance(source_manifest, dict):
        raise ValueError(f"Invalid source manifest in {source_manifest_url}")

    repositories = source_manifest.get("repositories")
    if not isinstance(repositories, list):
        raise ValueError(f"Repository list not found in {source_manifest_url}")

    for repository in repositories:
        if isinstance(repository, dict) and repository.get("path") == "runtime":
            runtime_commit_hash = repository.get("commitSha")
            if isinstance(runtime_commit_hash, str) and runtime_commit_hash:
                return runtime_commit_hash

    raise ValueError(f"Runtime commit hash not found in {source_manifest_url}")

@tracer.start_as_current_span("dotnet_get_repository")
def get_repository(repository: str) -> tuple[str, str]:
    url_path = urlparse(repository).path
    tokens = url_path.split("/")
    if len(tokens) != 3:
        raise ValueError('Unable to determine owner and repo from url.')
    owner = tokens[1]
    repo = tokens[2]

    return owner, repo

@tracer.start_as_current_span("dotnet_get_commit_date")
def get_commit_date(
    framework: str,
    commit_sha: str,
    repository: Optional[str] = None
) -> str:
    '''
    Gets the .NET Core committer date using the GitHub Web API from the
    repository.
    '''
    if not framework:
        raise ValueError('Target framework was not defined.')
    if not commit_sha:
        raise ValueError('.NET Commit sha was not defined.')

    build_timestamp = None
    sleep_time = 10 # Start with 10 second sleep timer

    if repository is None:
        core_sdk_frameworks = ChannelMap.get_supported_frameworks()
        urls: list[str] = []

        if framework in core_sdk_frameworks:
            # Try dotnet/dotnet first, then dotnet/sdk, then dotnet/core-sdk
            urls.append(f'https://github.com/dotnet/dotnet/commit/{commit_sha}.patch')
            urls.append(f'https://github.com/dotnet/sdk/commit/{commit_sha}.patch')
            urls.append(f'https://github.com/dotnet/core-sdk/commit/{commit_sha}.patch')
        else:
            # Fallback to cli
            urls.append(f'https://github.com/dotnet/cli/commit/{commit_sha}.patch')
    else:
        owner, repo = get_repository(repository)
        urls = [f'https://github.com/{owner}/{repo}/commit/{commit_sha}.patch']

    for retrycount in range(5):
        for url in urls:
            try:
                with urlopen(url) as response:
                    getLogger().info("Commit: %s", url)
                    patch = response.read().decode('utf-8')
                    dateMatch = search(r'^Date: (.+)$', patch, MULTILINE)
                    if dateMatch:
                        build_timestamp = datetime.datetime.strptime(
                            dateMatch.group(1), '%a, %d %b %Y %H:%M:%S %z'
                        ).astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                        getLogger().info(f"Got UTC timestamp {build_timestamp} from {dateMatch.group(1)}")
                        return build_timestamp
            except URLError as error:
                getLogger().warning(f"URL Error trying to get commit date from {url}; Reason: {error.reason}; Attempt {retrycount}")
            except Exception as error:
                getLogger().warning(f"Error trying to get commit date from {url}; {type(error).__name__}: {error}; Attempt {retrycount}")
        sleep(sleep_time)
        sleep_time = sleep_time * 2

    raise RuntimeError(f'Could not get timestamp for commit {commit_sha}')

def get_project_name(csproj_file: str) -> str:
    '''
    Gets the project name from the csproj file path
    '''
    return path.splitext(path.basename(path.abspath(csproj_file)))[0]

def get_main_assembly_path(
        bin_directory: str,
        project_name: str) -> str:
    '''
    Gets the main assembly path, as {project_name}.dll, or .exe
    '''
    exe=path.join(bin_directory, project_name + '.exe')
    if path.exists(exe):
        return exe

    dll=path.join(bin_directory, project_name + '.dll')
    if path.exists(dll):
        return dll

    raise ValueError(
        'Unable to find main assembly - {} or {} in {}'.format(exe, dll, bin_directory))

def get_build_directory(
        bin_directory: str,
        project_name: str,
        configuration: str,
        target_framework_moniker: str) -> str:
    '''
    Gets the  output directory where the built artifacts are in with
    respect to the specified bin_directory.
    '''
    with push_dir(bin_directory):
        return path.join(
            bin_directory,
            __find_build_directory(
                configuration=configuration,
                project_name=project_name,
                target_framework_moniker=target_framework_moniker,
            )
        )


def __find_build_directory(
        configuration: str,
        project_name: str,
        target_framework_moniker: str) -> str:
    '''
    Attempts to get the output directory where the built artifacts are in
    with respect to the current working directory.
    '''
    pattern = '**/{ProjectName}/**/{Configuration}/{TargetFramework}'.format(
        ProjectName=project_name,
        Configuration=configuration,
        TargetFramework=target_framework_moniker
    )

    for path_name in iglob(pattern, recursive=True):
        if path.isdir(path_name):
            return path_name

    raise ValueError(
        'Unable to determine directory for the specified pattern.')


def __get_directory(architecture: str) -> str:
    '''Gets the default directory where dotnet is to be installed.'''
    return path.join(get_tools_directory(), 'dotnet', architecture)

@tracer.start_as_current_span("dotnet_remove_dotnet")
def remove_dotnet(architecture: str) -> None:
    '''
    Removes the dotnet installed in the tools directory associated with the
    specified architecture.
    '''
    dotnet_path = __get_directory(architecture)
    if path.isdir(dotnet_path):
        rmtree(dotnet_path)

@tracer.start_as_current_span("dotnet_shutdown_server")
def shutdown_server(verbose:bool) -> None:
    '''
    Shuts down the dotnet server
    '''
    cmdline = [
        'dotnet', 'build-server', 'shutdown'
    ]
    try:
        RunCommand(cmdline, verbose=verbose).run(
            get_repo_root_path())
    except CalledProcessError:
        # Shutting down the build server can fail (see https://github.com/dotnet/sdk/issues/10573), so we'll do it by hand also
        # using os.system dirctly here instead of RunCommand as we don't want logging, and don't care if these fail.
        if platform == 'win32':
            system('TASKKILL /F /T /IM dotnet.exe 2> nul || TASKKILL /F /T /IM VSTest.Console.exe 2> nul || TASKKILL /F /T /IM msbuild.exe 2> nul')
        else:
            system('killall -9 dotnet 2> /dev/null || killall -9 VSTest.Console 2> /dev/null || killall -9 msbuild 2> /dev/null')

@tracer.start_as_current_span("dotnet_install")
def install(
        architecture: str,
        channels: list[str],
        versions: list[str],
        verbose: bool,
        install_dir: Optional[str] = None,
        azure_feed_url: Optional[str] = None,
        internal_build_key: Optional[str] = None,
        archive_path: Optional[str] = None) -> None:
    '''
    Downloads dotnet cli into the tools folder.
    '''
    if archive_path is not None and (platform != 'win32' or len(versions or channels) != 1):
        raise ValueError("Retaining an SDK archive requires one Windows SDK selection.")
    __log_script_header("Downloading DotNet Cli")

    if not install_dir:
        install_dir = __get_directory(architecture)
    makedirs(install_dir, exist_ok=True)

    getLogger().info("DotNet Install Path: '%s'", install_dir)

    # Download appropriate dotnet install script
    dotnetInstallScriptExtension = '.ps1' if platform == 'win32' else '.sh'
    dotnetInstallScriptName = 'dotnet-install' + dotnetInstallScriptExtension
    url = 'https://dot.net/v1/'
    dotnetInstallScriptUrl = url + dotnetInstallScriptName

    dotnetInstallScriptPath = path.join(install_dir, dotnetInstallScriptName)

    getLogger().info('Downloading %s', dotnetInstallScriptUrl)
    count = 0
    max_count = 10
    while count < max_count:
        try:
            with urlopen(dotnetInstallScriptUrl) as response:
                if "html" in response.info()['Content-Type']:
                    count = count + 1
                    sleep(count ** 2)
                    continue
                with open(dotnetInstallScriptPath, 'wb') as outfile:
                    outfile.write(response.read())
                    break
        except URLError as error:
            getLogger().warning(f"Could not download dotnet-install script from {dotnetInstallScriptUrl}; {error.reason}; Attempt {count}")
            count = count + 1
            sleep(count ** 2)
            continue
        except Exception as error:
            getLogger().warning(f"Could not download dotnet-install script from {dotnetInstallScriptUrl}; {type(error).__name__}; Attempt {count}")
            count = count + 1
            sleep(count ** 2)
            continue

    getLogger().info(f"Downloaded {dotnetInstallScriptUrl} OK")

    if count == max_count:
        getLogger().error("Fatal error: could not download dotnet-install script")
        raise Exception("Fatal error: could not download dotnet-install script")

    if platform != 'win32':
        chmod(dotnetInstallScriptPath, S_IRWXU)

    dotnetInstallInterpreter = [
        'powershell.exe',
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-Command',
        f'[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12; & "{dotnetInstallScriptPath}"'
    ] if platform == 'win32' else [dotnetInstallScriptPath]

    # If Version is supplied, pull down the specified version

    common_cmdline_args = dotnetInstallInterpreter + [
        '-InstallDir', install_dir,
        '-Architecture', architecture
    ]

    if archive_path is not None:
        common_cmdline_args += ['-KeepZip', '-ZipPath', archive_path]

    if azure_feed_url and internal_build_key:
        common_cmdline_args += ['-AzureFeed', azure_feed_url]
        common_cmdline_args += ['-FeedCredential', internal_build_key]

    # Shield subsequent `dotnet` invocations (e.g. `dotnet --info` in ci_setup.py)
    # from picking up an unrelated repo's global.json `paths` entry during the
    # SDK resolver's upward walk. In particular, dotnet/runtime's global.json
    # contains a `paths` entry that points the resolver at a `.dotnet` directory
    # installed by arcade -- which can hold an SDK older than the one the perf
    # scripts just installed into install_dir. We rewrite the upstream
    # global.json with the `sdk.paths` field removed, preserving all other
    # keys (notably `tools.dotnet`, which arcade's bootstrap requires to be
    # present), letting the perf-installed SDK win via standard `$host$`
    # resolution while keeping unrelated tooling functional.
    workspace_root = path.abspath(path.join(get_repo_root_path(), '..'))
    shield_global_json = path.join(workspace_root, 'global.json')
    try:
        if path.exists(shield_global_json):
            with open(shield_global_json, 'r') as f:
                shield_data = json.load(f)
            sdk_section = shield_data.get('sdk')
            if isinstance(sdk_section, dict) and 'paths' in sdk_section:
                removed_paths = sdk_section.pop('paths')
                with open(shield_global_json, 'w') as f:
                    json.dump(shield_data, f, indent=2)
                    f.write('\n')
                getLogger().info(
                    "Stripped sdk.paths=%s from %s to shield SDK resolver "
                    "from an unrelated repo's global.json",
                    removed_paths, shield_global_json)
    except (OSError, ValueError) as ex:
        getLogger().warning(
            "Could not shield global.json at %s: %s", shield_global_json, ex)

    # Install Runtime/SDKs
    if versions:
        for version in versions:
            cmdline_args = common_cmdline_args + ['-Version', version]
            RunCommand(cmdline_args, verbose=verbose, retry=1).run(
                get_repo_root_path()
            )

    # Only check channels if versions are not supplied.
    # When we supply a version, but still pull down with -Channel, we will use
    # whichever sdk is newer. So if we are trying to check an older version,
    # or if there is a new version between when we start a run and when we actually
    # run, we will be testing the "wrong" version, ie, not the version we specified.
    if (not versions) and channels:
        for channel in channels:
            cmdline_args = common_cmdline_args + ['-Channel', ChannelMap.get_branch(channel)]
            quality = ChannelMap.get_quality_from_channel(channel)
            if quality is not None:
                cmdline_args += ['-Quality', quality]
            RunCommand(cmdline_args, verbose=verbose, retry=1).run(
                get_repo_root_path()
            )

    setup_dotnet(install_dir)

@tracer.start_as_current_span(name="dotnet_setup_dotnet")
def setup_dotnet(dotnet_path: str):
    # Set DotNet Cli environment variables.
    environ['DOTNET_CLI_TELEMETRY_OPTOUT'] = '1'
    environ['DOTNET_MULTILEVEL_LOOKUP'] = '0'
    environ['UseSharedCompilation'] = 'false'
    environ['DOTNET_ROOT'] = dotnet_path

    # Add installed dotnet cli to PATH
    environ["PATH"] = dotnet_path + pathsep + environ["PATH"]

    # If we have copied dotnet from a different machine, then it may not be
    # marked as executable. Fix this.
    if platform != 'win32':
        chmod(path.join(dotnet_path, 'dotnet'), S_IRWXU)

def __add_arguments(parser: ArgumentParser) -> ArgumentParser:
    '''
    Adds new arguments to the specified ArgumentParser object.
    '''

    SUPPORTED_ARCHITECTURES = [
        'x64',
        'x86',
        'arm',
        'arm64',
    ]
    parser.add_argument(
        '--architecture',
        dest='architecture',
        required=False,
        default=get_machine_architecture(),
        choices=SUPPORTED_ARCHITECTURES,
        help='Architecture of DotNet Cli binaries to be installed.'
    )

    parser.add_argument(
        '--dotnet-versions',
        dest="dotnet_versions",
        required=False,
        nargs='+',
        default=[],
        type=version_type,
        help='Version of the dotnet cli to install in the A.B.C format'
    )

    return parser


def add_arguments(parser: ArgumentParser) -> ArgumentParser:
    '''
    Adds new arguments to the specified ArgumentParser object.
    '''
    parser = __add_arguments(parser)
    return parser


def __process_arguments(args: list[str]) -> Any:
    parser = ArgumentParser(
        description='DotNet Cli wrapper.',
        allow_abbrev=False
    )
    subparsers = parser.add_subparsers(
        title='Subcommands',
        description='Supported DotNet Cli subcommands',
        dest='install',
    )
    subparsers.required = True

    install_parser = subparsers.add_parser(
        'install',
        allow_abbrev=False,
        help='Installs dotnet cli',
    )

    install_parser.add_argument(
        '--channels',
        dest='channels',
        required=False,
        nargs='+',
        default=['main'],
        choices= ChannelMap.get_supported_channels(),
        help='Download DotNet Cli from the Channel specified.'
    )

    install_parser = __add_arguments(install_parser)

    # private install arguments.
    install_parser.add_argument(
        '--install-dir',
        dest='install_dir',
        required=False,
        type=str,
        help='''Path to where to install dotnet. Note that binaries will be '''
             '''placed directly in a given directory.''',
    )
    install_parser.add_argument(
        '-v', '--verbose',
        required=False,
        default=False,
        action='store_true',
        help='Turns on verbosity (default "False")',
    )

    return parser.parse_args(args)


def __main(argv: list[str]) -> None:
    validate_supported_runtime()
    args = __process_arguments(argv)
    setup_loggers(verbose=args.verbose)
    install(
        architecture=args.architecture,
        channels=args.channels,
        versions=args.dotnet_versions,
        verbose=args.verbose,
        install_dir=args.install_dir,
    )


if __name__ == "__main__":
    __main(argv[1:])
