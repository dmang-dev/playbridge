# The Windows shairport-sync build

shairport-sync has no official Windows release. The Windows wheel bundles a build of
shairport-sync **3.3.9** (classic AirPlay) for the MSYS2 runtime, with two small patches.

## Patches

[`patches/shairport-sync-3.3.9-windows.patch`](../patches/shairport-sync-3.3.9-windows.patch):

- **common.c:** the base64 helpers used for the AirPlay handshake are rewritten in plain C. The
  originals use OpenSSL BIO chains, which crash on the MSYS2 runtime.
- **mdns_tinysvcmdns.c:** service registration is skipped. On machines with more than one network
  adapter (for example with Hyper-V or WSL), tinysvcmdns announces the wrong address and iPhones
  can't connect. playbridge announces the `_raop._tcp` service itself, with Python's `zeroconf`,
  on the adapter that faces the speaker (or `interface_ip`).

The announced device ID must equal shairport's hardware address, which this build derives as
`MD5(name)[:6]`. iOS checks the two against each other and refuses the receiver if they differ;
`playbridge.advertiser.device_id()` computes the same value.

## Building

1. Install [MSYS2](https://www.msys2.org/) and open the **MSYS2 MSYS** shell (not MINGW64).
2. Install the toolchain:

   ```sh
   pacman -S --needed git make autoconf automake libtool gcc pkgconf \
             openssl-devel popt-devel libiconv-devel gettext-devel
   ```

3. Build libconfig and the patched shairport-sync:

   ```sh
   bash scripts/build-shairport-windows.sh build/windows
   ```

4. From a normal Windows prompt, copy the build, its DLLs and their licences into the package and
   build the wheel:

   ```powershell
   py scripts\vendor_windows.py --exe build\windows\shairport-sync\shairport-sync.exe `
      --shairport-src build\windows\shairport-sync --libconfig-src build\windows\libconfig --build
   ```

   This strips debug information (which holds the build machine's paths), checks that no local
   path is left, writes `NOTICE.txt`, and produces `dist\playbridge-<version>-py3-none-win_amd64.whl`.
   Run `py scripts\vendor_windows.py --clean` before building the universal wheel again.

## Running

playbridge starts `shairport-sync.exe` directly (no MSYS shell), with only its own folder on
`PATH`, so its bundled `msys-2.0.dll` is the one loaded. Starting it from an MSYS or Git Bash
shell while another `msys-2.0.dll` is already loaded makes it exit at once.

On first run, the bundled files are copied to `%LOCALAPPDATA%\playbridge\shairport\` and run from
there. Windows Firewall rules are tied to a program's path, so this keeps one rule valid across
upgrades of the Python package.

## Licences of the bundled files

| File | Project | Licence |
|---|---|---|
| shairport-sync.exe | shairport-sync 3.3.9 (patched) | MIT-style, with per-file notices |
| msys-config-15.dll | libconfig | LGPL-2.1 |
| msys-2.0.dll | MSYS2 runtime (Cygwin) | LGPL-3.0+ with the Cygwin linking exception |
| msys-crypto-4.dll | OpenSSL | Apache-2.0 |
| msys-popt-0.dll | popt | MIT |
| msys-iconv-2.dll | GNU libiconv | LGPL-2.1 (library) |
| msys-intl-8.dll | GNU gettext libintl | LGPL-2.1 |

The licence texts and source locations ship in the wheel under
`playbridge/_vendor/shairport/licenses/` and `NOTICE.txt`.
