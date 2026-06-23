#!/usr/bin/env python3
#
# Download MSVC CRT headers/libraries and the Windows SDK, process for
# case-sensitive filesystems, and generate an RPM spec.
#
# Components fetched:
#   - MSVC CRT: vcruntime.h, sal.h, C++ STL headers, libcmt.lib (VSIX from VS manifest)
#   - Windows SDK: stdio.h, windows.h, kernel32.lib, ucrt libs (NuGet)
#
# Usage:
#   python3 generate-msvc-rpm.py [--output-dir DIR] [--cache-dir DIR]

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

VS_CHANNELS = {
    "2022": "https://aka.ms/vs/17/release/channel",
    "2022-pre": "https://aka.ms/vs/17/pre/channel",
}

DEFAULT_CHANNEL = "2022"

NUGET_FLAT = "https://api.nuget.org/v3-flatcontainer"


def _ver_key(v):
    """Sort key for dotted version strings: numeric comparison per segment."""
    return tuple(int(x) for x in v.split("."))


def fetch_json(url):
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


def get_vs_manifest(channel_url):
    """Two-step resolution: channel → VS manifest with all packages."""
    channel = fetch_json(channel_url)
    for item in channel.get("channelItems", []):
        if item.get("id") == "Microsoft.VisualStudio.Manifests.VisualStudio":
            for payload in item.get("payloads", []):
                url = payload.get("url")
                if url:
                    return fetch_json(url)
    raise RuntimeError("Could not find VS manifest in channel data")


def discover_msvc_versions(manifest):
    """Find all MSVC toolchain versions in the manifest."""
    versions = {}
    for p in manifest.get("packages", []):
        pid = p.get("id", "")
        if (
            pid.startswith("Microsoft.VC.")
            and pid.endswith(".Tools.HostX64.TargetX64.base")
            and "premium" not in pid.lower()
        ):
            parts = pid.split(".")
            # e.g. Microsoft.VC.14.44.17.14.Tools.HostX64.TargetX64.base
            # version slug = "14.44.17.14"
            tool_idx = next(
                i for i, x in enumerate(parts) if x == "Tools"
            )
            ver_slug = ".".join(parts[2:tool_idx])
            versions[ver_slug] = p.get("version", "")
    return versions


def find_packages(manifest, msvc_ver):
    """Find CRT headers and libs packages for a given MSVC version."""
    prefix = f"Microsoft.VC.{msvc_ver}"
    result = {}
    for p in manifest.get("packages", []):
        pid = p.get("id", "")
        if not pid.startswith(prefix):
            continue
        pid_lower = pid.lower()
        key = None
        if pid.endswith(".CRT.Headers.base"):
            key = "crt_headers"
        elif pid.endswith(".CRT.x64.Desktop.base"):
            key = "crt_x64"
        elif pid.endswith(".CRT.ARM64.Desktop.base"):
            key = "crt_arm64"
        elif pid.endswith(".CRT.x64.Store.base"):
            key = "crt_x64_store"
        elif pid.endswith(".CRT.ARM64.Store.base"):
            key = "crt_arm64_store"
        if key:
            payloads = p.get("payloads", [])
            if payloads:
                result[key] = {
                    "id": pid,
                    "version": p.get("version", ""),
                    "url": payloads[0].get("url", ""),
                    "sha256": payloads[0].get("sha256", ""),
                    "size": payloads[0].get("size", 0),
                }
    return result


# ---------------------------------------------------------------------------
# NuGet helpers
# ---------------------------------------------------------------------------


def nuget_latest_version(package_id):
    """Get the latest version of a NuGet package."""
    url = f"{NUGET_FLAT}/{package_id.lower()}/index.json"
    versions = fetch_json(url)["versions"]
    return versions[-1]


def nuget_download_url(package_id, version):
    pid = package_id.lower()
    return f"{NUGET_FLAT}/{pid}/{version}/{pid}.{version}.nupkg"


def download(url, dest):
    if dest.exists():
        print(f"  cached: {dest.name}")
        return
    print(f"  fetching: {dest.name} ...")
    urllib.request.urlretrieve(url, dest)


def sha256sum(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_zip(zip_path, dest):
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(dest)


# ---------------------------------------------------------------------------
# Header/lib processing
# ---------------------------------------------------------------------------

_INCLUDE_RE = re.compile(
    r"""(^\s*\#\s*include\s*)(["<])([\w.\/\\]+)([">])""",
    re.MULTILINE,
)


def _fix_include_match(m):
    prefix, open_q, path, close_q = m.groups()
    fixed = path.lower().replace("\\", "/")
    return prefix + open_q + fixed + close_q


def lowercase_tree(path):
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            lower = name.lower()
            if name != lower:
                os.rename(os.path.join(root, name), os.path.join(root, lower))
        for name in dirs:
            lower = name.lower()
            if name != lower:
                src = os.path.join(root, name)
                dst = os.path.join(root, lower)
                if os.path.exists(dst):
                    _merge_trees(src, dst)
                else:
                    os.rename(src, dst)


def _merge_trees(src, dst):
    for item in os.listdir(src):
        s = os.path.join(src, item)
        d = os.path.join(dst, item)
        if os.path.isdir(s):
            if os.path.isdir(d):
                _merge_trees(s, d)
            else:
                existing = {n.lower(): n for n in os.listdir(dst)}
                if item.lower() in existing:
                    _merge_trees(s, os.path.join(dst, existing[item.lower()]))
                else:
                    shutil.move(s, d)
        else:
            shutil.move(s, d)
    try:
        os.rmdir(src)
    except OSError:
        pass


def fix_includes(path):
    for root, _dirs, files in os.walk(path):
        for name in files:
            fpath = os.path.join(root, name)
            try:
                with open(fpath, "r", encoding="utf-8", errors="surrogateescape") as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            new = _INCLUDE_RE.sub(_fix_include_match, content)
            if new != content:
                new = new.replace("\r\n", "\n")
                with open(fpath, "w", encoding="utf-8", errors="surrogateescape") as f:
                    f.write(new)


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def find_content_dir(extract_dir, subpath):
    """Find the versioned content directory inside an extracted vsix.

    Layout: Contents/VC/Tools/MSVC/<build_ver>/<subpath>
    """
    base = os.path.join(extract_dir, "Contents", "VC", "Tools", "MSVC")
    if not os.path.isdir(base):
        # Try case-insensitive
        for root, dirs, _files in os.walk(extract_dir):
            for d in dirs:
                if d.upper() == "MSVC":
                    base = os.path.join(root, d)
                    break
    if not os.path.isdir(base):
        return None
    for ver_dir in os.listdir(base):
        candidate = os.path.join(base, ver_dir, subpath)
        if os.path.isdir(candidate):
            return candidate
    return None


def find_sdk_dir(extract_dir, category):
    """Find versioned directory inside extracted Windows SDK NuGet.

    Layout: c/<category>/<ver>/...
    For libs: c/<libtype>/<arch>/...
    """
    base = os.path.join(extract_dir, "c", category)
    if not os.path.isdir(base):
        return None
    for ver_dir in sorted(os.listdir(base)):
        if ver_dir[0].isdigit():
            return os.path.join(base, ver_dir)
    return base


def assemble_tree(crt_extracts, sdk_headers_dir, sdk_libs_dirs, staging_dir):
    """Assemble the final directory tree.

    Output layout:
        include/msvc/     - MSVC CRT headers (vcruntime.h, STL, etc.)
        include/ucrt/     - UCRT headers (stdio.h, stdlib.h, etc.)
        include/shared/   - Windows SDK shared headers
        include/um/       - Windows SDK user-mode headers (windows.h, etc.)
        include/winrt/    - WinRT headers
        lib/<arch>/       - all .lib files (CRT + UCRT + SDK um)
    """
    # --- Include dirs ---
    crt_inc = os.path.join(staging_dir, "include", "msvc")
    os.makedirs(crt_inc, exist_ok=True)

    if "crt_headers" in crt_extracts:
        src = find_content_dir(crt_extracts["crt_headers"], "include")
        if src:
            shutil.copytree(src, crt_inc, dirs_exist_ok=True)
            print(f"  msvc headers: {len(os.listdir(crt_inc))} top-level entries")

    # SDK headers: ucrt, um, shared, winrt
    if sdk_headers_dir:
        inc_base = find_sdk_dir(sdk_headers_dir, "Include")
        if inc_base:
            for subdir in ["ucrt", "um", "shared", "winrt"]:
                src = os.path.join(inc_base, subdir)
                if os.path.isdir(src):
                    dst = os.path.join(staging_dir, "include", subdir)
                    os.makedirs(dst, exist_ok=True)
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                    count = sum(1 for _, _, f in os.walk(dst) for _ in f)
                    print(f"  sdk {subdir} headers: {count} files")

    # --- Libs ---
    for arch in ["x64", "arm64"]:
        lib_dir = os.path.join(staging_dir, "lib", arch)
        os.makedirs(lib_dir, exist_ok=True)

        # CRT libs (static from Desktop, DLL import libs from Store)
        for crt_key in [f"crt_{arch}", f"crt_{arch}_store"]:
            if crt_key in crt_extracts:
                src = find_content_dir(crt_extracts[crt_key], os.path.join("lib", arch))
                if src:
                    before = len([f for f in os.listdir(lib_dir) if f.lower().endswith(".lib")])
                    shutil.copytree(src, lib_dir, dirs_exist_ok=True)
                    after = len([f for f in os.listdir(lib_dir) if f.lower().endswith(".lib")])
                    label = "store" if "store" in crt_key else "desktop"
                    print(f"  {arch} crt {label} libs: {after - before} .lib files")

        # SDK libs (ucrt + um)
        if arch in sdk_libs_dirs:
            sdk_ext = sdk_libs_dirs[arch]
            for libtype in ["ucrt", "um"]:
                src = os.path.join(sdk_ext, "c", libtype, arch)
                if os.path.isdir(src):
                    before = len([f for f in os.listdir(lib_dir) if f.lower().endswith(".lib")])
                    shutil.copytree(src, lib_dir, dirs_exist_ok=True)
                    after = len([f for f in os.listdir(lib_dir) if f.lower().endswith(".lib")])
                    print(f"  {arch} sdk {libtype} libs: {after - before} .lib files")

    # --- License ---
    license_path = os.path.join(staging_dir, "LICENSE.txt")
    with open(license_path, "w") as f:
        f.write(
            "MICROSOFT SOFTWARE LICENSE TERMS\n"
            "MICROSOFT VISUAL C++ REDISTRIBUTABLE\n"
            "\n"
            "These headers and libraries are components of the Microsoft Visual C++\n"
            "Build Tools and Windows SDK, distributed under the Visual Studio and\n"
            "Windows SDK License Terms.\n"
            "\n"
            "See: https://visualstudio.microsoft.com/license-terms/vs2022-ga-community/\n"
            "See: https://developer.microsoft.com/en-us/windows/downloads/windows-sdk/\n"
            "\n"
            "This package is for local development use only and may not be\n"
            "redistributed. Do not upload to public package repositories.\n"
        )

    # --- Case-fix everything ---
    print("  lowercasing file names...")
    for sub in ["msvc", "ucrt", "um", "shared", "winrt"]:
        d = os.path.join(staging_dir, "include", sub)
        if os.path.isdir(d):
            lowercase_tree(d)
    for arch in ["x64", "arm64"]:
        d = os.path.join(staging_dir, "lib", arch)
        if os.path.isdir(d):
            lowercase_tree(d)

    print("  fixing #include directives...")
    for sub in ["msvc", "ucrt", "um", "shared", "winrt"]:
        d = os.path.join(staging_dir, "include", sub)
        if os.path.isdir(d):
            fix_includes(d)


def generate_pc_files(version, staging_dir):
    """Generate per-arch pkg-config files."""
    for arch, triple in [("x64", "x86_64-windows-msvc"), ("arm64", "aarch64-windows-msvc")]:
        if not os.path.isdir(os.path.join(staging_dir, "lib", arch)):
            continue
        pc_dir = os.path.join(staging_dir, "pkgconfig", arch)
        os.makedirs(pc_dir, exist_ok=True)

        inc_subdirs = []
        for sub in ["msvc", "ucrt", "um", "shared", "winrt"]:
            if os.path.isdir(os.path.join(staging_dir, "include", sub)):
                inc_subdirs.append(sub)

        cflags = " ".join(f"-isystem ${{includedir}}/{sub}" for sub in inc_subdirs)
        pc = (
            f"prefix=/usr\n"
            f"includedir=${{prefix}}/share/msvc/include\n"
            f"libdir=${{prefix}}/{triple}/lib/msvc\n"
            f"\n"
            f"Name: msvc-crt\n"
            f"Description: MSVC CRT and Windows SDK for cross-compilation\n"
            f"Version: {version}\n"
            f"Cflags: {cflags}\n"
            f"Libs: -Wl,/LIBPATH:${{libdir}}\n"
        )
        pc_path = os.path.join(pc_dir, "msvc-crt.pc")
        with open(pc_path, "w") as f:
            f.write(pc)
        print(f"  {pc_path}")


def create_tarball(staging_dir, tarball_name, output_dir):
    tarball_path = os.path.join(output_dir, tarball_name)
    basename = tarball_name.replace(".tar.xz", "")
    print(f"  creating {tarball_name} ...")
    with tarfile.open(tarball_path, "w:xz") as tf:
        tf.add(staging_dir, arcname=basename)
    return tarball_path


# ---------------------------------------------------------------------------
# Spec file
# ---------------------------------------------------------------------------


def generate_spec(version, msvc_ver, sdk_ver, tarball_name, tarball_sha256, pkg_info, output_dir):
    today = __import__("datetime").date.today()
    changelog_date = today.strftime("%a %b %d %Y")

    src_comments = "\n".join(
        f"# {key}: {info['id']} v{info['version']}\n#   {info['url']}"
        for key, info in pkg_info.items()
    )

    spec = f"""\
# Generated by generate-msvc-rpm.py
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
#   python3 generate-msvc-rpm.py --cache-dir .cache

Name:           msvc-crt
Version:        {version}
Release:        1%{{?dist}}
Summary:        MSVC CRT and Windows SDK for cross-compilation
License:        LicenseRef-Microsoft-MSVC
URL:            https://visualstudio.microsoft.com/downloads/

Source0:        msvc-crt-%{{version}}.tar.xz

BuildArch:      noarch

%description
Headers and import libraries from the Microsoft Visual C++ Runtime (CRT)
and Windows SDK, processed for use on case-sensitive filesystems (Linux).
Provides vcruntime.h, stdio.h, windows.h, and import libraries needed for
cross-compiling Windows applications using clang.

# ---------------------------------------------------------------------------
# Headers subpackage
# ---------------------------------------------------------------------------
%package -n msvc-crt-headers
Summary:        MSVC CRT and Windows SDK headers for cross-compilation

%description -n msvc-crt-headers
MSVC CRT headers (vcruntime.h, sal.h, C++ STL), UCRT headers (stdio.h),
and Windows SDK headers (windows.h, shared, WinRT). All filenames are
lowercased and #include directives are fixed for case-sensitive filesystems.

# ---------------------------------------------------------------------------
# x64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-crt-x64
Summary:        MSVC CRT and Windows SDK x64 libraries for cross-compilation
Requires:       msvc-crt-headers = %{{version}}-%{{release}}

%description -n msvc-crt-x64
x64 import libraries: MSVC CRT (libcmt.lib, msvcrt.lib), UCRT, and
Windows SDK (kernel32.lib, user32.lib, etc.). Includes a pkg-config file
for Meson integration via dependency('msvc-crt').

# ---------------------------------------------------------------------------
# ARM64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-crt-arm64
Summary:        MSVC CRT and Windows SDK ARM64 libraries for cross-compilation
Requires:       msvc-crt-headers = %{{version}}-%{{release}}

%description -n msvc-crt-arm64
ARM64 import libraries: MSVC CRT, UCRT, and Windows SDK. Includes a
pkg-config file for Meson integration via dependency('msvc-crt').

# ===========================================================================

%prep
%autosetup -n msvc-crt-%{{version}}

%build
# Pre-processed by generate-msvc-rpm.py; nothing to build.

%install
# Headers (msvc, ucrt, um, shared, winrt)
mkdir -p %{{buildroot}}%{{_datadir}}/msvc
cp -a include %{{buildroot}}%{{_datadir}}/msvc/include

# x64 libs + pkg-config
mkdir -p %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib
cp -a lib/x64 %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/msvc
mkdir -p %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig
cp -a pkgconfig/x64/msvc-crt.pc %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig/

# ARM64 libs + pkg-config
mkdir -p %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib
cp -a lib/arm64 %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/msvc
mkdir -p %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig
cp -a pkgconfig/arm64/msvc-crt.pc %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig/

%files -n msvc-crt-headers
%license LICENSE.txt
%dir %{{_datadir}}/msvc
%{{_datadir}}/msvc/include/

%files -n msvc-crt-x64
%license LICENSE.txt
%{{_prefix}}/x86_64-windows-msvc/lib/msvc/
%{{_prefix}}/x86_64-windows-msvc/lib/pkgconfig/

%files -n msvc-crt-arm64
%license LICENSE.txt
%{{_prefix}}/aarch64-windows-msvc/lib/msvc/
%{{_prefix}}/aarch64-windows-msvc/lib/pkgconfig/

%changelog
* {changelog_date} MSVC packager <msvc@fedora> - {version}-1
- Auto-generated from Visual Studio installer packages
"""
    spec_path = os.path.join(output_dir, "msvc-crt.spec")
    with open(spec_path, "w") as f:
        f.write(spec)
    return spec_path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Download MSVC CRT packages and generate RPM spec file"
    )
    parser.add_argument(
        "--msvc-version",
        help="MSVC toolchain version slug, e.g. '14.44.17.14' (default: latest)",
    )
    parser.add_argument(
        "--sdk-version",
        help="Windows SDK NuGet version, e.g. '10.0.26100.1' (default: latest)",
    )
    parser.add_argument(
        "--channel",
        default=DEFAULT_CHANNEL,
        choices=VS_CHANNELS.keys(),
        help="VS release channel (default: 2022)",
    )
    parser.add_argument(
        "--output-dir",
        default=".",
        help="Directory for the tarball and spec file (default: .)",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Cache directory for downloaded files (default: temp)",
    )
    parser.add_argument(
        "--list-versions",
        action="store_true",
        help="List available MSVC versions and exit",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Download, extract, and show package contents without building tarball",
    )
    args = parser.parse_args()

    channel_url = VS_CHANNELS[args.channel]
    print(f"Fetching VS channel manifest ({args.channel})...")
    manifest = get_vs_manifest(channel_url)

    versions = discover_msvc_versions(manifest)
    if not versions:
        print("ERROR: No MSVC toolchain versions found in manifest", file=sys.stderr)
        sys.exit(1)

    if args.list_versions:
        for ver, pkg_ver in sorted(versions.items(), key=lambda x: _ver_key(x[0])):
            print(f"  {ver}  (package version: {pkg_ver})")
        return

    # Pick version
    if args.msvc_version:
        msvc_ver = args.msvc_version
        if msvc_ver not in versions:
            print(f"ERROR: Version {msvc_ver} not found. Use --list-versions.", file=sys.stderr)
            sys.exit(1)
    else:
        msvc_ver = sorted(versions.keys(), key=_ver_key)[-1]
    print(f"Using MSVC version: {msvc_ver}")

    # Find packages
    pkg_info = find_packages(manifest, msvc_ver)
    if "crt_headers" not in pkg_info:
        print("ERROR: CRT headers package not found", file=sys.stderr)
        sys.exit(1)

    version = pkg_info["crt_headers"]["version"]
    print(f"CRT version: {version}")
    for key, info in pkg_info.items():
        print(f"  {key}: {info['id']} ({info['size'] / (1024*1024):.1f} MB)")

    # --- Windows SDK version ---
    if args.sdk_version:
        sdk_ver = args.sdk_version
    else:
        sdk_ver = nuget_latest_version("Microsoft.Windows.SDK.CPP")
    print(f"Windows SDK version: {sdk_ver}")

    # Set up directories
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.cache_dir:
        cache_dir = Path(args.cache_dir).resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        cleanup_cache = False
    else:
        import tempfile

        cache_dir = Path(tempfile.mkdtemp(prefix="msvc-cache-"))
        cleanup_cache = True

    try:
        # Download CRT VSIXes
        print("\nDownloading CRT packages:")
        vsix_paths = {}
        for key, info in pkg_info.items():
            fname = f"{info['id']}.vsix"
            dest = cache_dir / fname
            download(info["url"], dest)
            actual = sha256sum(dest)
            if info["sha256"] and actual != info["sha256"]:
                print(f"  WARNING: SHA256 mismatch for {fname}")
                print(f"    expected: {info['sha256']}")
                print(f"    actual:   {actual}")
            vsix_paths[key] = dest

        # Download Windows SDK NuGet packages
        print("\nDownloading Windows SDK packages:")
        sdk_nupkgs = {}
        for pkg_id in [
            "Microsoft.Windows.SDK.CPP",
            "Microsoft.Windows.SDK.CPP.x64",
            "Microsoft.Windows.SDK.CPP.arm64",
        ]:
            fname = f"{pkg_id}.{sdk_ver}.nupkg"
            dest = cache_dir / fname
            url = nuget_download_url(pkg_id, sdk_ver)
            download(url, dest)
            sdk_nupkgs[pkg_id] = dest

        # Extract CRT
        print("\nExtracting CRT packages:")
        import tempfile as _tf

        work_dir = Path(_tf.mkdtemp(prefix="msvc-work-"))
        crt_extracts = {}
        for key, vsix in vsix_paths.items():
            ext_dir = work_dir / key
            ext_dir.mkdir()
            print(f"  {key}: {vsix.name}")
            extract_zip(vsix, ext_dir)
            crt_extracts[key] = str(ext_dir)

        # Extract SDK
        print("\nExtracting Windows SDK packages:")
        sdk_headers_dir = None
        sdk_libs_dirs = {}
        for pkg_id, nupkg in sdk_nupkgs.items():
            ext_dir = work_dir / pkg_id.replace(".", "_")
            ext_dir.mkdir()
            print(f"  {pkg_id}: {nupkg.name}")
            extract_zip(nupkg, ext_dir)
            if pkg_id == "Microsoft.Windows.SDK.CPP":
                sdk_headers_dir = str(ext_dir)
            elif pkg_id.endswith(".x64"):
                sdk_libs_dirs["x64"] = str(ext_dir)
            elif pkg_id.endswith(".arm64"):
                sdk_libs_dirs["arm64"] = str(ext_dir)

        if args.inspect:
            print("\nCRT package contents:")
            for key, ext_dir in crt_extracts.items():
                print(f"\n=== {key} ===")
                content = find_content_dir(ext_dir, "include")
                if content:
                    count = sum(1 for _, _, f in os.walk(content) for _ in f)
                    print(f"  include/ ({count} files)")
                for arch in ["x64", "arm64"]:
                    content = find_content_dir(ext_dir, os.path.join("lib", arch))
                    if content:
                        count = sum(1 for _, _, f in os.walk(content) for _ in f)
                        print(f"  lib/{arch}/ ({count} files)")
            print("\n=== SDK headers ===")
            if sdk_headers_dir:
                inc = find_sdk_dir(sdk_headers_dir, "Include")
                if inc:
                    for sub in sorted(os.listdir(inc)):
                        subpath = os.path.join(inc, sub)
                        if os.path.isdir(subpath):
                            count = sum(1 for _, _, f in os.walk(subpath) for _ in f)
                            print(f"  {sub}/ ({count} files)")
            for arch, ext_dir in sdk_libs_dirs.items():
                print(f"\n=== SDK libs {arch} ===")
                for libtype in ["ucrt", "um"]:
                    d = os.path.join(ext_dir, "c", libtype, arch)
                    if os.path.isdir(d):
                        count = len([f for f in os.listdir(d) if f.endswith(".lib") or f.endswith(".Lib")])
                        print(f"  {libtype}/ ({count} .lib files)")
            shutil.rmtree(work_dir)
            return

        # Assemble
        print("\nAssembling directory tree:")
        staging = work_dir / f"msvc-crt-{version}"
        staging.mkdir()
        assemble_tree(crt_extracts, sdk_headers_dir, sdk_libs_dirs, str(staging))

        # Generate pkg-config files
        print("\nGenerating pkg-config files:")
        generate_pc_files(version, str(staging))

        # Tarball
        print("\nCreating tarball:")
        tarball_name = f"msvc-crt-{version}.tar.xz"
        tarball_path = create_tarball(str(staging), tarball_name, str(output_dir))
        tb_hash = sha256sum(tarball_path)
        tb_size = os.path.getsize(tarball_path)
        print(f"  {tarball_name}: {tb_size / (1024*1024):.1f} MB (sha256: {tb_hash})")

        # Spec
        print("\nGenerating spec file:")
        spec_path = generate_spec(
            version, msvc_ver, sdk_ver, tarball_name, tb_hash, pkg_info, str(output_dir)
        )
        print(f"  {spec_path}")

        # Summary
        print(f"\n{'='*60}")
        print("Output files:")
        print(f"  Tarball: {tarball_path}")
        print(f"  Spec:    {spec_path}")
        print(f"\nTo build the RPM:")
        print(f"  mkdir -p ~/rpmbuild/SOURCES")
        print(f"  cp {tarball_name} ~/rpmbuild/SOURCES/")
        print(f"  rpmbuild -ba {os.path.basename(spec_path)}")

        shutil.rmtree(work_dir)

    finally:
        if cleanup_cache:
            shutil.rmtree(cache_dir)


if __name__ == "__main__":
    main()
