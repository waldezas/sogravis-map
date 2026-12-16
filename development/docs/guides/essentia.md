# Essentia on Windows

Use WSL2 with Ubuntu 24.04 and Python 3.12. From Ubuntu, change into the
checkout (use `wslpath` if translating the Windows path) and run:

```bash
bash app/analysis/tagger/setup_wsl.sh
```

The script sets up `~/.venvs/essentia`, reuses `~/.cache/essentia-models`, and
installs the compatible `essentia-tensorflow==2.1b6.dev1389` wheel. Windows
Python does not need Essentia. The launcher passes the selected state root to
the WSL process; the tagger reads the settings and writes
`user_data/analysis/essentia_tags.json`.

To check the launcher’s WSL prerequisites without analyzing music:

```bash
~/.venvs/essentia/bin/python -m app.analysis.tagger.tag_essentia --help
bash -n app/analysis/tagger/setup_wsl.sh
```

If WSL is unavailable, the helper logs a fallback and CLAP labels are used.
Check that WSL can access the Windows drive and that FFmpeg and libsndfile are
installed if a format fails to decode. See [weight licenses](../licenses/models.md)
before distributing or using the models commercially.
