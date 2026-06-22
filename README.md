# msvc-crt — MSVC cross-compilation for Meson on Linux

Download Microsoft Visual C++ headers and libraries, process them for
case-sensitive filesystems, and generate a Meson subproject for
cross-compiling Windows applications with Clang.

## What it fetches

| Source | Contents | Format |
|--------|----------|--------|
| VS installer manifest | MSVC CRT: `vcruntime.h`, C++ STL headers, `libcmt.lib` | VSIX (zip) |
| NuGet | Windows SDK: `stdio.h`, `windows.h`, `kernel32.lib`, UCRT libs | .nupkg (zip) |

All filenames are lowercased and `#include` directives are patched so
headers work on ext4/btrfs/xfs.

## Requirements

- Python 3
- Clang + LLD (`dnf install clang lld`)
- Meson + Ninja (`dnf install meson ninja-build`)

## Quick start

Generate the subproject (downloads ~250 MB, cached for reruns):

```sh
python3 msvc-generate-meson.py --cache-dir .cache --output-dir msvc-crt
```

Use it in your Meson project:

```sh
# Link or copy into your project
ln -s /path/to/msvc-crt subprojects/msvc-crt

# Configure and build
meson setup builddir --cross-file x86_64-windows-msvc.txt
ninja -C builddir
```

### Example

The `hello-msvc/` directory has a minimal working example:

```sh
cd hello-msvc
ln -s ../msvc-crt subprojects/msvc-crt
meson setup builddir --cross-file x86_64-windows-msvc.txt
ninja -C builddir
file builddir/hello.exe
# PE32+ executable for MS Windows (console), x86-64
```

## Meson integration

In your `meson.build`:

```meson
msvc_crt_dep = dependency('msvc-crt')
executable('app', 'main.c', dependencies: msvc_crt_dep)
```

The subproject provides include paths for MSVC CRT, UCRT, and Windows SDK
headers, plus a `/LIBPATH:` so the linker resolves import libraries
(`kernel32.lib`, `libcmt.lib`, etc.) automatically.

## Cross file

A cross file for x86_64 is included at `hello-msvc/x86_64-windows-msvc.txt`.
Key settings:

- `b_vscrt = 'static_from_buildtype'` — use the static CRT (we don't ship
  the DLL CRT import libs)
- `/nodefaultlib:oldnames` — suppress a legacy POSIX compat lib that isn't
  included

## Generator options

```
python3 msvc-generate-meson.py [options]

--msvc-version VERSION    MSVC toolchain version slug (default: latest)
--sdk-version VERSION     Windows SDK NuGet version (default: latest)
--channel {2022,2022-pre} VS release channel (default: 2022)
--output-dir DIR          Output directory (default: msvc-crt)
--cache-dir DIR           Cache for downloads (default: temp)
--list-versions           List available MSVC versions and exit
--inspect                 Show package contents without generating output
```

## License

The generator scripts are unlicensed. The downloaded MSVC and Windows SDK
files are proprietary — see the generated `LICENSE.txt`. Do not upload the
output to public repositories.
