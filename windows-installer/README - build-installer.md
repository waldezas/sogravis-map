# Windows setup ZIP

This guide is for building the Windows distribution. For app features,
recipient setup, requirements, and uninstall instructions, see the main
[Sogravis Map README](../README.md).

## Build

On the build PC, run `Build-Installer.bat` from this folder. It uses the
repository virtual environment or an existing Python 3.11+ installation to
create a ZIP in `installer-output/`. The script reports the ZIP path, SHA-256
hash, and build time.

Building the ZIP does not download models or runtime dependencies and does not
require Docker or Inno Setup.

## How setup works

The ZIP contains the app, setup scripts, dependency locks, and the main
`README.md`. On the recipient PC, extract the ZIP and run
`Start-Sogravis.bat`. Setup downloads and installs the managed Python
environment, FFmpeg, CLAP, and the WSL-based Essentia environment. These
components are kept with the installation; existing Windows Python and Linux
distributions are not modified.

After setup, `Uninstall-Sogravis.bat` removes this installation and its
managed components, with an option to keep maps and settings. It does not
remove music, shared WSL components, or other Sogravis installations.
