#!/bin/sh
# Invoked only as root in the verified, dedicated distribution.
set -eu
stage="$1"
export DEBIAN_FRONTEND=noninteractive
echo "Installing signed Ubuntu packages..."
apt-get -o APT::Update::Error-Mode=any update
apt-get install -y --no-install-recommends python3.12 python3.12-venv ffmpeg libsndfile1 ca-certificates
id sogravis >/dev/null 2>&1 || useradd -m -s /bin/bash sogravis
python3.12 -m venv /opt/essentia-venv
/opt/essentia-venv/bin/python -m pip install --no-index --find-links="$stage/wheels" --require-hashes -r "$stage/requirements.txt"
mkdir -p /opt/essentia-models /sogravis
cp -R "$stage/models/." /opt/essentia-models/
rm -rf /sogravis/app
cp -R "$stage/app" /sogravis/app
chmod -R a+rX /opt/essentia-models /sogravis
cd /sogravis
su -s /bin/sh sogravis -c '/opt/essentia-venv/bin/python -B -c "import essentia.standard as e; import app.analysis.tagger.tag_essentia; assert hasattr(e, \"TensorflowPredictEffnetDiscogs\") and hasattr(e, \"TensorflowPredict2D\")"'
echo "Testing the tagger with generated audio (not your music)..."
cp "$stage/smoke_essentia.py" /sogravis/smoke_essentia.py
# Run as a module so the same /sogravis package imports are exercised.
su -s /bin/sh sogravis -c '/opt/essentia-venv/bin/python -B -m smoke_essentia'
