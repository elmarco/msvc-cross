#!/usr/bin/env python3
#
# Download MSVC CRT headers and libraries from the Visual Studio installer
# manifest, process for case-sensitive filesystems, and generate an RPM spec.
#
# The MSVC CRT packages (vcruntime.h, sal.h, libcmt.lib, etc.) are distributed
# through the VS installer, not public NuGet. This script fetches the VS
# channel manifest, discovers the latest MSVC toolchain version, downloads
# the CRT headers and per-arch library packages (.vsix = zip), and produces
# a tarball + spec suitable for rpmbuild.
#
# Usage:
#   python3 generate-msvc-rpm.py [--version VERSION] [--output-dir DIR] [--cache-dir DIR]

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

VS_CHANNELS = {
    "2022": "https://aka.ms/vs/17/release/channel",
    "2022-pre": "https://aka.ms/vs/17/pre/channel",
}

DEFAULT_CHANNEL = "2022"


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


def extract_vsix(vsix_path, dest):
    import zipfile

    with zipfile.ZipFile(vsix_path, "r") as zf:
        zf.extractall(dest)


# ---------------------------------------------------------------------------
# Header/lib processing (same approach as generate-wdk-rpm.py)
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


def assemble_tree(extracts, staging_dir):
    inc_dir = os.path.join(staging_dir, "include")
    lib_x64_dir = os.path.join(staging_dir, "lib", "x64")
    lib_arm64_dir = os.path.join(staging_dir, "lib", "arm64")
    os.makedirs(inc_dir, exist_ok=True)

    # Headers
    if "crt_headers" in extracts:
        src = find_content_dir(extracts["crt_headers"], "include")
        if src:
            shutil.copytree(src, inc_dir, dirs_exist_ok=True)
            print(f"  headers: {len(os.listdir(inc_dir))} top-level entries")

    # x64 libs (static from Desktop, DLL import libs from Store)
    for crt_key, lib_dir in [("crt_x64", lib_x64_dir), ("crt_x64_store", lib_x64_dir)]:
        if crt_key in extracts:
            src = find_content_dir(extracts[crt_key], os.path.join("lib", "x64"))
            if src:
                os.makedirs(lib_dir, exist_ok=True)
                before = len([f for f in os.listdir(lib_dir) if f.endswith(".lib")])
                shutil.copytree(src, lib_dir, dirs_exist_ok=True)
                after = len([f for f in os.listdir(lib_dir) if f.endswith(".lib")])
                label = "store" if "store" in crt_key else "desktop"
                print(f"  x64 crt {label} libs: {after - before} .lib files")

    # ARM64 libs (static from Desktop, DLL import libs from Store)
    for crt_key, lib_dir in [("crt_arm64", lib_arm64_dir), ("crt_arm64_store", lib_arm64_dir)]:
        if crt_key in extracts:
            src = find_content_dir(extracts[crt_key], os.path.join("lib", "arm64"))
            if src:
                os.makedirs(lib_dir, exist_ok=True)
                before = len([f for f in os.listdir(lib_dir) if f.endswith(".lib")])
                shutil.copytree(src, lib_dir, dirs_exist_ok=True)
                after = len([f for f in os.listdir(lib_dir) if f.endswith(".lib")])
                label = "store" if "store" in crt_key else "desktop"
                print(f"  arm64 crt {label} libs: {after - before} .lib files")

    # Generate license notice (VSIX packages don't embed license text)
    license_path = os.path.join(staging_dir, "LICENSE.txt")
    with open(license_path, "w") as f:
        f.write(
            "MICROSOFT SOFTWARE LICENSE TERMS\n"
            "MICROSOFT VISUAL C++ REDISTRIBUTABLE\n"
            "\n"
            "These headers and libraries are components of the Microsoft Visual C++\n"
            "Build Tools, distributed under the Visual Studio License Terms.\n"
            "\n"
            "See: https://visualstudio.microsoft.com/license-terms/vs2022-ga-community/\n"
            "\n"
            "This package is for local development use only and may not be\n"
            "redistributed. Do not upload to public package repositories.\n"
        )

    print("  lowercasing file names...")
    lowercase_tree(inc_dir)
    if os.path.isdir(lib_x64_dir):
        lowercase_tree(lib_x64_dir)
    if os.path.isdir(lib_arm64_dir):
        lowercase_tree(lib_arm64_dir)

    print("  fixing #include directives...")
    fix_includes(inc_dir)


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


def generate_spec(version, msvc_ver, tarball_name, tarball_sha256, pkg_info, output_dir):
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
#
# Upstream VS installer packages:
{src_comments}
#
# NOTE: The MSVC CRT is distributed under Microsoft's proprietary license.
# This package cannot be hosted on COPR or in Fedora repositories.
# Build it locally with rpmbuild.
#
# To regenerate:
#   python3 generate-msvc-rpm.py --cache-dir .cache

Name:           msvc-crt
Version:        {version}
Release:        1%{{?dist}}
Summary:        Microsoft MSVC CRT headers and libraries for cross-compilation
License:        LicenseRef-Microsoft-MSVC
URL:            https://visualstudio.microsoft.com/downloads/

Source0:        msvc-crt-%{{version}}.tar.xz

BuildArch:      noarch

%description
Headers and import libraries from the Microsoft Visual C++ Runtime (CRT),
processed for use on case-sensitive filesystems (Linux). Provides vcruntime.h,
sal.h, STL headers, and static CRT libraries needed for cross-compiling
Windows user-mode applications using clang.

# ---------------------------------------------------------------------------
# Headers subpackage
# ---------------------------------------------------------------------------
%package -n msvc-crt-headers
Summary:        MSVC CRT and STL headers for cross-compiling Windows applications

%description -n msvc-crt-headers
MSVC C/C++ runtime headers including vcruntime.h, sal.h, vadefs.h, and the
full C++ Standard Library headers. All filenames are lowercased and #include
directives are fixed for case-sensitive filesystems.

# ---------------------------------------------------------------------------
# x64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-crt-x64
Summary:        MSVC CRT x64 libraries for cross-compilation
Requires:       msvc-crt-headers = %{{version}}-%{{release}}

%description -n msvc-crt-x64
x64 CRT libraries (static: libcmt.lib, libvcruntime.lib; DLL import:
msvcrt.lib, vcruntime.lib, etc.) from Microsoft Visual C++, installed
under /usr/x86_64-windows-msvc/lib/msvc/.

# ---------------------------------------------------------------------------
# ARM64 libraries
# ---------------------------------------------------------------------------
%package -n msvc-crt-arm64
Summary:        MSVC CRT ARM64 libraries for cross-compilation
Requires:       msvc-crt-headers = %{{version}}-%{{release}}

%description -n msvc-crt-arm64
ARM64 CRT libraries (static and DLL import) from Microsoft Visual C++,
installed under /usr/aarch64-windows-msvc/lib/msvc/.

# ===========================================================================

%prep
%autosetup -n msvc-crt-%{{version}}

%build
# Pre-processed by generate-msvc-rpm.py; nothing to build.

%install
# Headers
mkdir -p %{{buildroot}}%{{_datadir}}/msvc
cp -a include %{{buildroot}}%{{_datadir}}/msvc/include

# x64 libs
mkdir -p %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib
cp -a lib/x64 %{{buildroot}}%{{_prefix}}/x86_64-windows-msvc/lib/msvc

# ARM64 libs
mkdir -p %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib
cp -a lib/arm64 %{{buildroot}}%{{_prefix}}/aarch64-windows-msvc/lib/msvc

%files -n msvc-crt-headers
%license LICENSE.txt
%dir %{{_datadir}}/msvc
%{{_datadir}}/msvc/include/

%files -n msvc-crt-x64
%license LICENSE.txt
%{{_prefix}}/x86_64-windows-msvc/lib/msvc/

%files -n msvc-crt-arm64
%license LICENSE.txt
%{{_prefix}}/aarch64-windows-msvc/lib/msvc/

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
        # Download
        print("\nDownloading packages:")
        vsix_paths = {}
        for key, info in pkg_info.items():
            fname = f"{info['id']}.vsix"
            dest = cache_dir / fname
            download(info["url"], dest)
            # Verify SHA256
            actual = sha256sum(dest)
            if info["sha256"] and actual != info["sha256"]:
                print(f"  WARNING: SHA256 mismatch for {fname}")
                print(f"    expected: {info['sha256']}")
                print(f"    actual:   {actual}")
            vsix_paths[key] = dest

        # Extract
        print("\nExtracting packages:")
        import tempfile as _tf

        work_dir = Path(_tf.mkdtemp(prefix="msvc-work-"))
        extracts = {}
        for key, vsix in vsix_paths.items():
            ext_dir = work_dir / key
            ext_dir.mkdir()
            print(f"  {key}: {vsix.name}")
            extract_vsix(vsix, ext_dir)
            extracts[key] = str(ext_dir)

        if args.inspect:
            print("\nPackage contents:")
            for key, ext_dir in extracts.items():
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
            shutil.rmtree(work_dir)
            return

        # Assemble
        print("\nAssembling directory tree:")
        staging = work_dir / f"msvc-crt-{version}"
        staging.mkdir()
        assemble_tree(extracts, str(staging))

        # Tarball
        print("\nCreating tarball:")
        tarball_name = f"msvc-crt-{version}.tar.xz"
        tarball_path = create_tarball(str(staging), tarball_name, str(output_dir))
        tb_hash = sha256sum(tarball_path)
        tb_size = os.path.getsize(tarball_path)
        print(f"  {tarball_name}: {tb_size / (1024*1024):.1f} MB (sha256: {tb_hash})")

        # Spec
        print("\nGenerating spec file:")
        spec_path = generate_spec(version, msvc_ver, tarball_name, tb_hash, pkg_info, str(output_dir))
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
