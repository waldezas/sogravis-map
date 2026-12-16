#!/usr/bin/env bash
# One-shot Essentia setup for WSL2 Ubuntu.
#
# Installs the system libraries, creates a dedicated Python 3.12 virtualenv,
# installs essentia-tensorflow, and downloads the MTG models.
# Safe to re-run: every step is idempotent.
#
#   bash app/analysis/tagger/setup_wsl.sh
#
# Needs sudo (you will be asked for your WSL password).
set -euo pipefail

VENV="$HOME/.venvs/essentia"
MODELS="$HOME/.cache/essentia-models"
BASE="https://essentia.upf.edu/models"
# Only this build ships a cp312 manylinux wheel. Newer builds are source-only.
PIN="essentia-tensorflow==2.1b6.dev1389"

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

say "Checking Python"
PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
echo "python3 = $PYVER"
if [[ "$PYVER" != "3.12" ]]; then
  echo "This guide is verified on Python 3.12 (Ubuntu 24.04)."
  echo "On $PYVER the pinned wheel will not install. Use Ubuntu 24.04, or edit PIN."
  exit 1
fi

say "Installing system packages"
need_sudo=0
command -v ffmpeg >/dev/null 2>&1 || need_sudo=1
ldconfig -p 2>/dev/null | grep -q 'libsndfile' || need_sudo=1
if [[ ! -x "$VENV/bin/python" ]]; then
  # python3.12-venv is what provides ensurepip; test by trying, cheaply.
  python3 -c 'import ensurepip' >/dev/null 2>&1 || need_sudo=1
fi

if [[ "$need_sudo" -eq 1 ]]; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3.12-venv python3-pip ffmpeg libsndfile1 curl
else
  echo "already present (ffmpeg, libsndfile, venv support)"
fi

say "Creating virtualenv at $VENV"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install --quiet --upgrade pip

say "Installing Essentia (this downloads ~400 MB)"
"$VENV/bin/pip" install --quiet "$PIN" numpy

say "Verifying the install"
TF_CPP_MIN_LOG_LEVEL=3 CUDA_VISIBLE_DEVICES="" "$VENV/bin/python" - <<'PY'
import essentia
essentia.log.infoActive = False
essentia.log.warningActive = False
import essentia.standard as es
print("essentia", essentia.__version__)
for a in ("TensorflowPredictEffnetDiscogs", "TensorflowPredict2D"):
    assert hasattr(es, a), a
print("algorithms ok")
PY

say "Downloading models to $MODELS"
mkdir -p "$MODELS/feature" "$MODELS/heads"

fetch() {  # url  destination
  if [[ -s "$2" ]]; then
    echo "  cached  $(basename "$2")"
  else
    echo "  get     $(basename "$2")"
    curl -fsSL --retry 3 --max-time 300 "$1" -o "$2"
  fi
}

fetch "$BASE/feature-extractors/discogs-effnet/discogs-effnet-bs64-1.pb" \
      "$MODELS/feature/discogs-effnet-bs64-1.pb"
fetch "$BASE/feature-extractors/discogs-effnet/discogs-effnet-bs64-1.json" \
      "$MODELS/feature/discogs-effnet-bs64-1.json"

heads=(
  "genre_discogs400/genre_discogs400-discogs-effnet-1"
  "mtg_jamendo_moodtheme/mtg_jamendo_moodtheme-discogs-effnet-1"
  "mtg_jamendo_genre/mtg_jamendo_genre-discogs-effnet-1"
  "mtg_jamendo_instrument/mtg_jamendo_instrument-discogs-effnet-1"
  "voice_instrumental/voice_instrumental-discogs-effnet-1"
)
for spec in "${heads[@]}"; do
  d="${spec%%/*}"; n="${spec##*/}"
  mkdir -p "$MODELS/heads/$d"
  fetch "$BASE/classification-heads/$spec.pb"   "$MODELS/heads/$d/$n.pb"
  fetch "$BASE/classification-heads/$spec.json" "$MODELS/heads/$d/$n.json"
done

say "Done"
du -sh "$MODELS"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cat <<EOF

Next: smoke-test the tagger on five tracks

  cd "$REPO"
  "$VENV/bin/python" -m app.analysis.tagger.tag_essentia --limit 5

Then tag the whole library

  "$VENV/bin/python" -m app.analysis.tagger.tag_essentia

EOF
