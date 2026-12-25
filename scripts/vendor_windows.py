"""Copy a Windows shairport-sync build, its MSYS2 DLLs and their licenses into the package,
then (optionally) build the win_amd64 wheel.

    python scripts/vendor_windows.py --exe PATH\\shairport-sync.exe \
        --shairport-src PATH\\shairport-sync --libconfig-src PATH\\libconfig [--build]
    python scripts/vendor_windows.py --clean

The DLL list matches `ldd shairport-sync.exe` for the build made by
scripts/build-shairport-windows.sh.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "src" / "playbridge" / "_vendor" / "shairport"

DLLS = {  # file -> MSYS2 package it comes from (for the NOTICE)
    "msys-2.0.dll": "msys2-runtime",
    "msys-crypto-4.dll": "libopenssl",
    "msys-popt-0.dll": "popt",
    "msys-iconv-2.dll": "libiconv",
    "msys-intl-8.dll": "libintl (gettext)",
    "msys-config-15.dll": "libconfig (built from source)",
}

NOTICE = """\
Third-party software bundled with the Windows build of playbridge
=================================================================

shairport-sync.exe
  shairport-sync 3.3.9, https://github.com/mikebrady/shairport-sync
  Built for the MSYS2 runtime with the changes in patches/shairport-sync-3.3.9-windows.patch
  (in the playbridge source repository) using scripts/build-shairport-windows.sh.
  Licenses: licenses/shairport-sync-LICENSES.txt (MIT-style, plus the per-file notices it lists).

msys-config-15.dll
  libconfig, https://github.com/hyperrealm/libconfig - LGPL-2.1 (licenses/LGPL-2.1.txt).
  Built unmodified from source.

msys-2.0.dll
  MSYS2 runtime (a Cygwin fork), https://github.com/msys2/msys2-runtime
  Licenses: licenses/CYGWIN_LICENSE.txt and licenses/COPYING-cygwin.txt (LGPL-3.0-or-later with
  the Cygwin linking exception).

msys-crypto-4.dll
  OpenSSL, https://www.openssl.org - Apache-2.0 (licenses/OpenSSL-LICENSE.txt).

msys-popt-0.dll
  popt, https://github.com/rpm-software-management/popt - MIT (licenses/popt-LICENSE.txt).

msys-iconv-2.dll
  GNU libiconv, https://www.gnu.org/software/libiconv/ - library under LGPL-2.1
  (licenses/LGPL-2.1.txt).

msys-intl-8.dll
  GNU gettext libintl, https://www.gnu.org/software/gettext/ - LGPL-2.1 (licenses/LGPL-2.1.txt).

Source code: the MSYS2 DLLs are unmodified binaries from the MSYS2 project; their exact sources
are published at https://github.com/msys2/MSYS2-packages and https://repo.msys2.org/msys/sources/.
Package versions used for this build:
{versions}
The libraries are loaded dynamically and can be replaced with other builds of the same name.
"""


def find_license(candidates: list[Path]) -> Path | None:
    return next((p for p in candidates if p.is_file()), None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path)
    ap.add_argument("--shairport-src", type=Path, help="shairport-sync source tree (for LICENSES)")
    ap.add_argument("--libconfig-src", type=Path, help="libconfig source tree (for LGPL text)")
    ap.add_argument("--msys-root", type=Path, default=Path(r"C:\msys64"))
    ap.add_argument("--build", action="store_true", help="build the win_amd64 wheel afterwards")
    ap.add_argument("--clean", action="store_true", help="remove the vendored files")
    args = ap.parse_args()

    if args.clean:
        shutil.rmtree(VENDOR.parent, ignore_errors=True)
        print(f"removed {VENDOR.parent}")
        return 0
    if not (args.exe and args.shairport_src and args.libconfig_src):
        ap.error("--exe, --shairport-src and --libconfig-src are required")

    bins = [args.msys_root / "usr" / "bin", args.msys_root / "usr" / "local" / "bin"]
    shutil.rmtree(VENDOR.parent, ignore_errors=True)
    (VENDOR / "licenses").mkdir(parents=True)
    (VENDOR.parent / "__init__.py").write_text("")
    shutil.copy2(args.exe, VENDOR / "shairport-sync.exe")
    for dll in DLLS:
        src = find_license([b / dll for b in bins])
        if src is None:
            raise SystemExit(f"{dll} not found in {bins}")
        shutil.copy2(src, VENDOR / dll)

    # The locally built files carry debug info with the build machine's paths; drop it.
    strip = args.msys_root / "usr" / "bin" / "strip.exe"
    built = [VENDOR / "shairport-sync.exe", VENDOR / "msys-config-15.dll"]
    if strip.is_file():
        subprocess.run([str(strip), "--strip-debug", *map(str, built)], check=True)
    else:
        print(f"warning: {strip} not found; debug info (with local paths) left in place")
    for path in built:
        data = path.read_bytes()
        for marker in (b"/c/Users/", b"C:\\Users\\", b"/home/"):
            if marker in data:
                raise SystemExit(f"{path.name} still contains a local path ({marker!r}); "
                                 "rebuild without -g or strip it")

    share = args.msys_root / "usr" / "share"
    licenses = {
        "shairport-sync-LICENSES.txt": [args.shairport_src / "LICENSES"],
        "LGPL-2.1.txt": [args.libconfig_src / "LICENSE", args.libconfig_src / "COPYING.LIB"],
        "CYGWIN_LICENSE.txt": [share / "doc" / "Cygwin" / "CYGWIN_LICENSE"],
        "COPYING-cygwin.txt": [share / "doc" / "Cygwin" / "COPYING"],
        "OpenSSL-LICENSE.txt": [share / "licenses" / "libopenssl" / "LICENSE.txt"],
        "popt-LICENSE.txt": [share / "licenses" / "popt" / "LICENSE"],
    }
    for name, candidates in licenses.items():
        src = find_license(candidates)
        if src is None:
            raise SystemExit(f"license for {name} not found in {candidates}")
        shutil.copy2(src, VENDOR / "licenses" / name)

    pacman = args.msys_root / "usr" / "bin" / "pacman.exe"
    try:
        q = subprocess.run([str(pacman), "-Q", "msys2-runtime", "libopenssl", "popt", "libiconv",
                            "libintl"], capture_output=True, text=True, check=True).stdout
        versions = "".join(f"  {line}\n" for line in q.splitlines())
    except (OSError, subprocess.CalledProcessError):
        versions = "  (pacman not available when vendoring)\n"
    (VENDOR / "NOTICE.txt").write_text(NOTICE.format(versions=versions), encoding="utf-8")

    env = {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"), "PATH": str(VENDOR)}
    out = subprocess.run([str(VENDOR / "shairport-sync.exe"), "-V"], capture_output=True,
                         text=True, env=env, timeout=10)
    print("vendored:", (out.stdout or out.stderr).strip())

    if args.build:
        env = dict(os.environ, PLAYBRIDGE_PLAT_NAME="win_amd64")
        subprocess.run([sys.executable, "-m", "pip", "wheel", str(ROOT), "--no-deps",
                        "--no-build-isolation", "-w", str(ROOT / "dist")], check=True, env=env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
