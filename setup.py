"""Build hook for the optional Windows wheel that bundles shairport-sync.

The normal wheel is pure Python (py3-none-any): on macOS and Linux shairport-sync comes from
Homebrew or the distribution. For Windows, `scripts/vendor_windows.py` copies a shairport-sync
build into src/playbridge/_vendor/shairport/ and then builds with PLAYBRIDGE_PLAT_NAME=win_amd64,
which tags the wheel as platform-specific so pip only installs it on 64-bit Windows.
"""

import os
from pathlib import Path

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel

PLAT = os.environ.get("PLAYBRIDGE_PLAT_NAME", "").strip()
VENDOR = Path(__file__).parent / "src" / "playbridge" / "_vendor" / "shairport"
HAS_VENDOR = (VENDOR / "shairport-sync.exe").is_file()


class PlatformAwareWheel(bdist_wheel):
    def finalize_options(self):
        super().finalize_options()
        if PLAT and not HAS_VENDOR:
            raise SystemExit(f"PLAYBRIDGE_PLAT_NAME={PLAT} but no shairport build in {VENDOR}; "
                             "run scripts/vendor_windows.py first")
        if HAS_VENDOR and not PLAT:
            raise SystemExit(f"{VENDOR} holds Windows binaries; remove it (or run "
                             "scripts/vendor_windows.py --clean) before building the universal wheel")
        if PLAT:
            self.root_is_pure = False

    def get_tag(self):
        if PLAT:
            return "py3", "none", PLAT
        return super().get_tag()


setup(cmdclass={"bdist_wheel": PlatformAwareWheel})
