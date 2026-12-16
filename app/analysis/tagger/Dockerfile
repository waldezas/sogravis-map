# Optional Docker path for the Essentia tagger.
#
# WSL2 is the recommended setup (see development/docs/guides/essentia.md); this image
# exists for isolation / reproducibility. Essentia and the models are baked in,
# so the container needs no network at run time.
#
#   docker build -t music-tagger -f app/analysis/tagger/Dockerfile .
#   docker run --rm -v "<library>:/music:ro" -v "<repo>/user_data:/user_data" music-tagger --music-dir /music

FROM python:3.12-slim

ENV TF_CPP_MIN_LOG_LEVEL=3 \
    CUDA_VISIBLE_DEVICES="" \
    PYTHONUNBUFFERED=1 \
    ESSENTIA_MODELS=/opt/essentia-models

# ffmpeg decodes mp3/m4a/ogg, libsndfile handles wav/flac.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libsndfile1 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Only this build ships a cp312 manylinux wheel.
RUN pip install --no-cache-dir "essentia-tensorflow==2.1b6.dev1389" numpy

RUN mkdir -p "$ESSENTIA_MODELS/feature" "$ESSENTIA_MODELS/heads" \
 && B=https://essentia.upf.edu/models \
 && curl -fsSL "$B/feature-extractors/discogs-effnet/discogs-effnet-bs64-1.pb" \
      -o "$ESSENTIA_MODELS/feature/discogs-effnet-bs64-1.pb" \
 && curl -fsSL "$B/feature-extractors/discogs-effnet/discogs-effnet-bs64-1.json" \
      -o "$ESSENTIA_MODELS/feature/discogs-effnet-bs64-1.json" \
 && for spec in \
      genre_discogs400/genre_discogs400-discogs-effnet-1 \
      mtg_jamendo_moodtheme/mtg_jamendo_moodtheme-discogs-effnet-1 \
      mtg_jamendo_genre/mtg_jamendo_genre-discogs-effnet-1 \
      mtg_jamendo_instrument/mtg_jamendo_instrument-discogs-effnet-1 \
      voice_instrumental/voice_instrumental-discogs-effnet-1 \
    ; do \
      d="${spec%%/*}"; n="${spec##*/}"; \
      mkdir -p "$ESSENTIA_MODELS/heads/$d"; \
      curl -fsSL "$B/classification-heads/$spec.pb"   -o "$ESSENTIA_MODELS/heads/$d/$n.pb"; \
      curl -fsSL "$B/classification-heads/$spec.json" -o "$ESSENTIA_MODELS/heads/$d/$n.json"; \
    done

WORKDIR /sogravis
COPY app/__init__.py app/
COPY app/core/__init__.py app/core/paths.py app/core/
COPY app/analysis/tagger/tag_essentia.py app/analysis/tagger/evidence_reuse.py app/analysis/tagger/

# Only the analysis file inside the mounted user data directory is written.
ENTRYPOINT ["python", "-m", "app.analysis.tagger.tag_essentia", "--models", "/opt/essentia-models", "--user-data", "/user_data"]
