# msvc-crt — MSVC cross-compilation from Linux

Download Microsoft Visual C++ headers and libraries, process them for
case-sensitive filesystems, and package them for cross-compiling Windows
applications from Linux using Clang.

## What it fetches

| Source | Contents | Format |
|--------|----------|--------|
| VS installer manifest | MSVC CRT headers (`vcruntime.h`, C++ STL), static libs (`libcmt.lib`), DLL import libs (`msvcrt.lib`) | VSIX (zip) |
| NuGet | Windows SDK headers (`stdio.h`, `windows.h`), UCRT libs, Win32 import libs (`kernel32.lib`) | .nupkg (zip) |

Supported architectures: x86_64 and ARM64.

All filenames are lowercased and `#include` directives are patched so
headers work on ext4/btrfs/xfs.

## Generators

### Meson subproject (`msvc-generate-meson.py`)

Produces a ready-to-use Meson subproject directory with headers, libs,
and a `meson.build` that exposes `dependency('msvc-crt')`.

```sh
python3 msvc-generate-meson.py --cache-dir .cache --output-dir msvc-crt
```

### RPM package (`generate-msvc-rpm.py`)

Produces a tarball and spec file for building RPMs locally. The output
cannot be hosted on COPR or Fedora repos due to Microsoft's license.

```sh
python3 generate-msvc-rpm.py --cache-dir .cache
rpmbuild -ba msvc-crt.spec
```

## Requirements

- Python 3
- Clang + LLD (`dnf install clang lld`)
- Meson + Ninja (`dnf install meson ninja-build`)

## Quick start (Meson)

Generate the subproject (downloads ~350 MB, cached for reruns):

```sh
python3 msvc-generate-meson.py --cache-dir .cache --output-dir msvc-crt
```

Use it in your Meson project:

```sh
ln -s /path/to/msvc-crt subprojects/msvc-crt
meson setup builddir --cross-file x86_64-windows-msvc.txt
ninja -C builddir
```

In your `meson.build`:

```meson
msvc_crt_dep = dependency('msvc-crt')
executable('app', 'main.c', dependencies: msvc_crt_dep)
```

The subproject provides system include paths for MSVC CRT, UCRT, and
Windows SDK headers, plus a library search path so the linker resolves
import libraries (`kernel32.lib`, `libcmt.lib`, etc.) automatically.

## Example project

The `hello-msvc/` directory has a working example:

```sh
cd hello-msvc
ln -s ../msvc-crt subprojects/msvc-crt
meson setup builddir --cross-file x86_64-windows-msvc.txt
ninja -C builddir
file builddir/hello.exe
# PE32+ executable for MS Windows (console), x86-64
```

## Cross file

A cross file for x86_64 is included at `hello-msvc/x86_64-windows-msvc.txt`.
Both static and DLL CRT linking are supported — Meson's `b_vscrt` option
works as expected (defaults to DLL CRT in debug, static in release).

For static CRT with no DLL dependencies beyond `KERNEL32.dll`:

```sh
meson setup builddir --cross-file x86_64-windows-msvc.txt -Db_vscrt=mt
```

## Generator options

Both generators accept similar options:

```
--msvc-version VERSION    MSVC toolchain version slug (default: latest)
--channel {2022,2022-pre} VS release channel (default: 2022)
--cache-dir DIR           Cache for downloads (default: temp)
--list-versions           List available MSVC versions and exit
--inspect                 Show package contents without generating output
```

The Meson generator also accepts:

```
--sdk-version VERSION     Windows SDK NuGet version (default: latest)
--output-dir DIR          Output directory (default: msvc-crt)
```

## License

The generator scripts are unlicensed. The downloaded MSVC and Windows SDK
files are proprietary — see the generated `LICENSE.txt`. Do not upload the
output to public repositories.
