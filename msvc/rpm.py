"""RPM spec and source tarball generator for MSVC CRT + Windows SDK."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

from msvc.common import (
    MsvcContext,
    add_common_args,
    cleanup,
    prepare,
    sha256sum,
)


# ---------------------------------------------------------------------------
# RPM-specific generation
# ---------------------------------------------------------------------------

ARCH_TRIPLES = [
    ("x64", "x86_64-windows-msvc", "x86_64", "AMD64", "msvc"),
    ("arm64", "aarch64-windows-msvc", "aarch64", "ARM64", "msvc-arm64"),
]


def generate_pc_files(version: str, staging_dir: str) -> None:
    """Generate per-arch pkg-config files."""
    inc_subdirs = _find_include_subdirs(staging_dir)

    for arch, triple, *_ in ARCH_TRIPLES:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        pc_dir = os.path.join(staging_dir, "pkgconfig", arch)
        os.makedirs(pc_dir, exist_ok=True)

        cflags = " ".join(f"-isystem ${{includedir}}/{sub}" for sub in inc_subdirs)
        pc = (
            f"prefix=/usr\n"
            f"includedir=${{prefix}}/share/msvc/include\n"
            f"libdir=${{prefix}}/{triple}/lib/msvc\n"
            f"\n"
            f"Name: msvc-cross\n"
            f"Description: MSVC CRT and Windows SDK for cross-compilation\n"
            f"Version: {version}\n"
            f"Cflags: {cflags}\n"
            f"Libs: -Wl,/LIBPATH:${{libdir}}\n"
        )
        pc_path = os.path.join(pc_dir, "msvc-cross.pc")
        with open(pc_path, "w") as f:
            f.write(pc)
        print(f"  {pc_path}")


def _find_include_subdirs(staging_dir: str) -> list[str]:
    subdirs = []
    for sub in ["msvc", "ucrt", "um", "shared", "winrt"]:
        if os.path.isdir(os.path.join(staging_dir, "include", sub)):
            subdirs.append(sub)
    return subdirs


def generate_personality_files(staging_dir: str) -> None:
    """Generate per-arch pkgconf personality files."""
    inc_subdirs = _find_include_subdirs(staging_dir)
    inc_paths = ":".join(f"/usr/share/msvc/include/{s}" for s in inc_subdirs)

    for arch, triple, *_ in ARCH_TRIPLES:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        out_dir = os.path.join(staging_dir, "personality")
        os.makedirs(out_dir, exist_ok=True)

        personality = (
            f"Triplet: {triple}\n"
            f"DefaultSearchPaths: /usr/{triple}/lib/pkgconfig\n"
            f"SystemIncludePaths: {inc_paths}\n"
            f"SystemLibraryPaths: /usr/{triple}/lib/msvc\n"
        )
        path = os.path.join(out_dir, f"{triple}.personality")
        with open(path, "w") as f:
            f.write(personality)
        print(f"  {path}")


def generate_cross_files(staging_dir: str) -> None:
    """Generate per-arch Meson cross files."""
    for arch, triple, cpu, *_ in ARCH_TRIPLES:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        out_dir = os.path.join(staging_dir, "cross")
        os.makedirs(out_dir, exist_ok=True)

        cross = (
            f"[binaries]\n"
            f"c = 'clang'\n"
            f"cpp = 'clang++'\n"
            f"ar = 'llvm-lib'\n"
            f"ld = 'lld-link'\n"
            f"strip = 'true'\n"
            f"windres = 'llvm-rc'\n"
            f"pkg-config = '{triple}-pkg-config'\n"
            f"\n"
            f"[built-in options]\n"
            f"c_args = ['--target={triple}']\n"
            f"cpp_args = ['--target={triple}']\n"
            f"c_link_args = ['--target={triple}', '-fuse-ld=lld']\n"
            f"cpp_link_args = ['--target={triple}', '-fuse-ld=lld']\n"
            f"\n"
            f"[host_machine]\n"
            f"system = 'windows'\n"
            f"cpu_family = '{cpu}'\n"
            f"cpu = '{cpu}'\n"
            f"endian = 'little'\n"
        )
        path = os.path.join(out_dir, f"{triple}.txt")
        with open(path, "w") as f:
            f.write(cross)
        print(f"  {path}")


def generate_cmake_toolchains(staging_dir: str) -> None:
    """Generate per-arch CMake toolchain files."""
    inc_subdirs = _find_include_subdirs(staging_dir)
    inc_flags = " ".join(f"-isystem /usr/share/msvc/include/{s}" for s in inc_subdirs)

    for arch, triple, _cpu, cmake_proc, *_ in ARCH_TRIPLES:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        out_dir = os.path.join(staging_dir, "cross")
        os.makedirs(out_dir, exist_ok=True)

        toolchain = (
            f'set(CMAKE_SYSTEM_NAME Windows)\n'
            f'set(CMAKE_SYSTEM_PROCESSOR {cmake_proc})\n'
            f'\n'
            f'if(NOT DEFINED ENV{{CC}})\n'
            f'  set(CMAKE_C_COMPILER clang)\n'
            f'endif()\n'
            f'if(NOT DEFINED ENV{{CXX}})\n'
            f'  set(CMAKE_CXX_COMPILER clang++)\n'
            f'endif()\n'
            f'set(CMAKE_C_COMPILER_TARGET {triple})\n'
            f'set(CMAKE_CXX_COMPILER_TARGET {triple})\n'
            f'\n'
            f'set(CMAKE_LINKER lld-link)\n'
            f'set(CMAKE_AR llvm-lib)\n'
            f'set(CMAKE_RC_COMPILER llvm-rc)\n'
            f'\n'
            f'set(CMAKE_C_FLAGS_INIT "{inc_flags}")\n'
            f'set(CMAKE_CXX_FLAGS_INIT "${{CMAKE_C_FLAGS_INIT}}")\n'
            f'set(CMAKE_EXE_LINKER_FLAGS_INIT "-fuse-ld=lld -Wl,/LIBPATH:/usr/{triple}/lib/msvc")\n'
            f'set(CMAKE_SHARED_LINKER_FLAGS_INIT "${{CMAKE_EXE_LINKER_FLAGS_INIT}}")\n'
            f'set(CMAKE_MODULE_LINKER_FLAGS_INIT "${{CMAKE_EXE_LINKER_FLAGS_INIT}}")\n'
            f'\n'
            f'set(CMAKE_FIND_ROOT_PATH /usr/{triple})\n'
            f'set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)\n'
            f'set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)\n'
            f'set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)\n'
            f'set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)\n'
        )
        path = os.path.join(out_dir, f"toolchain-{triple}.cmake")
        with open(path, "w") as f:
            f.write(toolchain)
        print(f"  {path}")


def generate_helper_scripts(staging_dir: str) -> None:
    """Generate per-arch msvc-{cmake,config,make,meson} wrapper scripts."""
    inc_subdirs = _find_include_subdirs(staging_dir)
    inc_flags = " ".join(f"-isystem /usr/share/msvc/include/{s}" for s in inc_subdirs)

    for arch, triple, _cpu, _cmake_proc, prefix in ARCH_TRIPLES:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        out_dir = os.path.join(staging_dir, "bin")
        os.makedirs(out_dir, exist_ok=True)

        lib_flags = f"-Wl,/LIBPATH:/usr/{triple}/lib/msvc"

        env_block = (
            f'export CC="${{CC:-clang}}"\n'
            f'export CXX="${{CXX:-clang++}}"\n'
            f'export CFLAGS="--target={triple} {inc_flags} $CFLAGS"\n'
            f'export CXXFLAGS="--target={triple} {inc_flags} $CXXFLAGS"\n'
            f'export LDFLAGS="--target={triple} -fuse-ld=lld {lib_flags} $LDFLAGS"\n'
            f'export AR="${{AR:-llvm-lib}}"\n'
            f'export RANLIB="${{RANLIB:-true}}"\n'
            f'export STRIP="${{STRIP:-true}}"\n'
            f'export RC="${{RC:-llvm-rc}}"\n'
        )

        scripts = {
            f"{prefix}-meson": (
                f"#!/bin/sh\n"
                f"exec meson setup "
                f"--cross-file /usr/share/msvc-cross/{triple}.txt "
                f'"$@"\n'
            ),
            f"{prefix}-cmake": (
                f"#!/bin/sh\n"
                f"exec cmake "
                f"-DCMAKE_TOOLCHAIN_FILE=/usr/share/msvc-cross/toolchain-{triple}.cmake "
                f'"$@"\n'
            ),
            f"{prefix}-config": (
                f"#!/bin/sh\n"
                f"{env_block}"
                f'exec ./configure --host={triple} "$@"\n'
            ),
            f"{prefix}-make": (
                f"#!/bin/sh\n"
                f"{env_block}"
                f'exec make "$@"\n'
            ),
        }

        for name, content in scripts.items():
            path = os.path.join(out_dir, name)
            with open(path, "w") as f:
                f.write(content)
            os.chmod(path, 0o755)
            print(f"  {path}")


def create_tarball(staging_dir: str, tarball_name: str, output_dir: str) -> str:
    tarball_path = os.path.join(output_dir, tarball_name)
    basename = tarball_name.replace(".tar.xz", "")
    print(f"  creating {tarball_name} ...")
    with tarfile.open(tarball_path, "w:xz") as tf:
        tf.add(staging_dir, arcname=basename)
    return tarball_path


def generate_spec(
    version: str,
    msvc_ver: str,
    sdk_ver: str,
    tarball_name: str,
    tarball_sha256: str,
    pkg_info: dict,
    output_dir: str,
) -> str:
    today = __import__("datetime").date.today()
    changelog_date = today.strftime("%a %b %d %Y")

    src_comments = "\n".join(
        f"# {key}: {info['id']} v{info['version']}\n#   {info['url']}"
        for key, info in pkg_info.items()
    )

    spec = f"""\
# Generated by ./gen rpm
# MSVC toolchain version: {msvc_ver}
# Package version (CRT headers): {version}
# Windows SDK version: {sdk_ver}
#
# Upstream VS installer packages:
{src_comments}
# sdk_headers: Microsoft.Windows.SDK.CPP v{sdk_ver}
# sdk_x64: Microsoft.Windows.SDK.CPP.x64 v{sdk_ver}
# sdk_arm64: Microsoft.Windows.SDK.CPP.arm64 v{sdk_ver}
#
# NOTE: The MSVC CRT and Windows SDK are distributed under Microsoft's
# proprietary license. This package cannot be hosted on COPR or in Fedora
# repositories. Build it locally with rpmbuild.
#
# To regenerate:
#   ./gen rpm --cache-dir .cache

Name:           msvc-cross
Version:        {version}
Release:        1%{{?dist}}
Summary:        MSVC CRT and Windows SDK for cross-compilation
License:        LicenseRef-Microsoft-MSVC
URL:            https://visualstudio.microsoft.com/downloads/

Source0:        msvc-cross-%{{version}}.tar.xz

BuildArch:      noarch

%description
Headers and import libraries from the Microsoft Visual C++ Runtime (CRT)
and Windows SDK, processed for use on case-sensitive filesystems (Linux).
Provides vcruntime.h, stdio.h, windows.h, and import libraries needed for
cross-compiling Windows applications using clang.

# ---------------------------------------------------------------------------
# Headers subpackage
# ---------------------------------------------------------------------------
%package -n msvc-cross-headers
Summary:        MSVC CRT and Windows SDK headers for cross-compilation

%description -n msvc-cross-headers
MSVC CRT headers (vcruntime.h, sal.h, C++ STL), UCRT headers (stdio.h),
and Windows SDK headers (windows.h, shared, WinRT). All filenames are
lowercased and #include directives are fixed for case-sensitive filesystems.

# ---------------------------------------------------------------------------
# x64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-cross-x64
Summary:        MSVC CRT and Windows SDK x64 libraries for cross-compilation
Requires:       msvc-cross-headers = %{{version}}-%{{release}}
Requires:       pkgconf-pkg-config
Requires:       clang
Requires:       lld

%description -n msvc-cross-x64
x64 import libraries: MSVC CRT (libcmt.lib, msvcrt.lib), UCRT, and
Windows SDK (kernel32.lib, user32.lib, etc.). Includes a Meson cross file,
a pkgconf personality, and a pkg-config file for integration via
dependency('msvc-cross').

# ---------------------------------------------------------------------------
# ARM64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-cross-arm64
Summary:        MSVC CRT and Windows SDK ARM64 libraries for cross-compilation
Requires:       msvc-cross-headers = %{{version}}-%{{release}}
Requires:       pkgconf-pkg-config
Requires:       clang
Requires:       lld

%description -n msvc-cross-arm64
ARM64 import libraries: MSVC CRT, UCRT, and Windows SDK. Includes a
Meson cross file, a pkgconf personality, and a pkg-config file for
integration via dependency('msvc-cross').

# ===========================================================================

%prep
%autosetup -n msvc-cross-%{{version}}

%build
# Pre-processed by ./gen rpm; nothing to build.

%install
# Headers (msvc, ucrt, um, shared, winrt)
mkdir -p %{{buildroot}}%{{_datadir}}/msvc
cp -a include %{{buildroot}}%{{_datadir}}/msvc/include

# x64
mkdir -p %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib
cp -a lib/x64 %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/msvc
mkdir -p %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig
cp -a pkgconfig/x64/msvc-cross.pc %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig/
mkdir -p %{{buildroot}}%{{_datadir}}/msvc-cross
cp -a cross/x86_64-windows-msvc.txt %{{buildroot}}%{{_datadir}}/msvc-cross/
cp -a cross/toolchain-x86_64-windows-msvc.cmake %{{buildroot}}%{{_datadir}}/msvc-cross/
mkdir -p %{{buildroot}}%{{_datadir}}/pkgconfig/personality.d
cp -a personality/x86_64-windows-msvc.personality %{{buildroot}}%{{_datadir}}/pkgconfig/personality.d/
mkdir -p %{{buildroot}}%{{_bindir}}
ln -s pkgconf %{{buildroot}}%{{_bindir}}/x86_64-windows-msvc-pkg-config
install -m 755 bin/msvc-cmake %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-config %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-make %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-meson %{{buildroot}}%{{_bindir}}/

# ARM64
mkdir -p %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib
cp -a lib/arm64 %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/msvc
mkdir -p %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig
cp -a pkgconfig/arm64/msvc-cross.pc %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig/
cp -a cross/aarch64-windows-msvc.txt %{{buildroot}}%{{_datadir}}/msvc-cross/
cp -a cross/toolchain-aarch64-windows-msvc.cmake %{{buildroot}}%{{_datadir}}/msvc-cross/
cp -a personality/aarch64-windows-msvc.personality %{{buildroot}}%{{_datadir}}/pkgconfig/personality.d/
ln -s pkgconf %{{buildroot}}%{{_bindir}}/aarch64-windows-msvc-pkg-config
install -m 755 bin/msvc-arm64-cmake %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-arm64-config %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-arm64-make %{{buildroot}}%{{_bindir}}/
install -m 755 bin/msvc-arm64-meson %{{buildroot}}%{{_bindir}}/

%files -n msvc-cross-headers
%license LICENSE.txt
%dir %{{_datadir}}/msvc
%{{_datadir}}/msvc/include/

%files -n msvc-cross-x64
%license LICENSE.txt
%{{_prefix}}/x86_64-windows-msvc/lib/msvc/
%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig/
%{{_datadir}}/msvc-cross/x86_64-windows-msvc.txt
%{{_datadir}}/msvc-cross/toolchain-x86_64-windows-msvc.cmake
%{{_datadir}}/pkgconfig/personality.d/x86_64-windows-msvc.personality
%{{_bindir}}/x86_64-windows-msvc-pkg-config
%{{_bindir}}/msvc-cmake
%{{_bindir}}/msvc-config
%{{_bindir}}/msvc-make
%{{_bindir}}/msvc-meson

%files -n msvc-cross-arm64
%license LICENSE.txt
%{{_prefix}}/aarch64-windows-msvc/lib/msvc/
%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig/
%{{_datadir}}/msvc-cross/aarch64-windows-msvc.txt
%{{_datadir}}/msvc-cross/toolchain-aarch64-windows-msvc.cmake
%{{_datadir}}/pkgconfig/personality.d/aarch64-windows-msvc.personality
%{{_bindir}}/aarch64-windows-msvc-pkg-config
%{{_bindir}}/msvc-arm64-cmake
%{{_bindir}}/msvc-arm64-config
%{{_bindir}}/msvc-arm64-make
%{{_bindir}}/msvc-arm64-meson

%changelog
* {changelog_date} MSVC packager <msvc@fedora> - {version}-1
- Auto-generated from Visual Studio installer packages
"""
    spec_path = os.path.join(output_dir, "msvc-cross.spec")
    with open(spec_path, "w") as f:
        f.write(spec)
    return spec_path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download MSVC CRT + Windows SDK and generate an RPM spec"
    )
    add_common_args(parser)
    parser.add_argument(
        "--output-dir",
        default=".",
        help="Directory for the tarball and spec file (default: .)",
    )
    install_group = parser.add_mutually_exclusive_group()
    install_group.add_argument(
        "--install",
        action="store_true",
        default=None,
        help="Build and install RPMs after generation",
    )
    install_group.add_argument(
        "--no-install",
        action="store_true",
        help="Skip RPM build/install (just generate spec and tarball)",
    )
    args = parser.parse_args()

    ctx = prepare(args)
    if ctx is None:
        return

    try:
        output_dir = Path(args.output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        print("\nGenerating pkg-config files:")
        generate_pc_files(ctx.version, ctx.staging_dir)

        print("\nGenerating pkgconf personality files:")
        generate_personality_files(ctx.staging_dir)

        print("\nGenerating Meson cross files:")
        generate_cross_files(ctx.staging_dir)

        print("\nGenerating CMake toolchain files:")
        generate_cmake_toolchains(ctx.staging_dir)

        print("\nGenerating helper scripts:")
        generate_helper_scripts(ctx.staging_dir)

        print("\nCreating tarball:")
        tarball_name = f"msvc-cross-{ctx.version}.tar.xz"
        tarball_path = create_tarball(ctx.staging_dir, tarball_name, str(output_dir))
        tb_hash = sha256sum(tarball_path)
        tb_size = os.path.getsize(tarball_path)
        print(f"  {tarball_name}: {tb_size / (1024*1024):.1f} MB (sha256: {tb_hash})")

        print("\nGenerating spec file:")
        spec_path = generate_spec(
            ctx.version,
            ctx.msvc_ver,
            ctx.sdk_ver,
            tarball_name,
            tb_hash,
            ctx.pkg_info,
            str(output_dir),
        )
        print(f"  {spec_path}")

        print(f"\n{'='*60}")
        print("Output files:")
        print(f"  Tarball: {tarball_path}")
        print(f"  Spec:    {spec_path}")

        if args.install:
            do_install = True
        elif args.no_install:
            do_install = False
        else:
            do_install = input("\nBuild and install the RPMs? [y/N] ").strip().lower() == "y"

        if do_install:
            _build_and_install(tarball_path, spec_path)
        else:
            print(f"\nTo build the RPM manually:")
            print(f"  mkdir -p ~/rpmbuild/SOURCES")
            print(f"  cp {tarball_name} ~/rpmbuild/SOURCES/")
            print(f"  rpmbuild -ba {os.path.basename(spec_path)}")
    finally:
        cleanup(ctx)


def _build_and_install(tarball_path: str, spec_path: str) -> None:
    sources_dir = Path.home() / "rpmbuild" / "SOURCES"
    sources_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tarball_path, sources_dir)

    print("\nBuilding RPMs...")
    result = subprocess.run(["rpmbuild", "-ba", spec_path])
    if result.returncode != 0:
        print("rpmbuild failed.", file=__import__("sys").stderr)
        return

    rpms_dir = Path.home() / "rpmbuild" / "RPMS" / "noarch"
    rpms = sorted(rpms_dir.glob("msvc-cross-*.rpm"))
    if not rpms:
        print("No RPMs found after build.", file=__import__("sys").stderr)
        return

    cmd = ["sudo", "dnf", "reinstall", "-y", *[str(r) for r in rpms]]
    print(f"\n$ {' '.join(cmd)}")
    subprocess.run(cmd)
