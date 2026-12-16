"""Verify the tagger in its dedicated environment using only generated audio."""
import array
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import wave


def main():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        music = root / "music"
        music.mkdir()
        rate = 44100
        one_second = array.array("h", (
            round(5000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(rate)))
        with wave.open(str(music / "generated.wav"), "wb") as audio:
            audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            audio.writeframes(one_second.tobytes() * 10)
        state = root / "state"
        subprocess.run([sys.executable, "-B", "-m", "app.analysis.tagger.tag_essentia",
                        "--music-dir", str(music), "--user-data", str(state),
                        "--models", "/opt/essentia-models", "--quiet"], check=True,
                       timeout=300)
        output = json.loads((state / "analysis" / "essentia_tags.json").read_bytes())
        if list(output["tracks"]) != ["generated.wav"] or output["meta"]["partial"]:
            raise RuntimeError("Bundled Essentia did not produce valid synthetic-track evidence")


if __name__ == "__main__":
    main()
