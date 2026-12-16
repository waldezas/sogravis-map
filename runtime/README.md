# Windows runtime

From the project root in PowerShell, create the virtual environment if needed
and install its dependencies:

```powershell
py -3.13 -m venv runtime\venv
.\runtime\venv\Scripts\python.exe -m pip install -r runtime\requirements.txt
```

Use `start.bat` to open Sogravis Map. For a direct build or a read-only check:

```powershell
.\runtime\venv\Scripts\python.exe -m app.core.explorer
.\runtime\venv\Scripts\python.exe -m app.core.explorer --check
```

The audio decoder uses `ffmpeg` on `PATH` when libsndfile cannot read a format.
Essentia has a separate Linux virtual environment; run
`bash app/analysis/tagger/setup_wsl.sh` in WSL2 Ubuntu from the project root.
