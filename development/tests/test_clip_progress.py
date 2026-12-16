import contextlib
import io
import sys
import types
import unittest
from unittest.mock import patch

import numpy as np

from app.core import explorer


class Tensor:
    def __init__(self, data):
        self.data = np.asarray(data, dtype=np.float32)
        self.shape = self.data.shape

    def norm(self, dim, keepdim):
        return Tensor(np.linalg.norm(self.data, axis=dim, keepdims=keepdim))

    def __truediv__(self, other):
        return Tensor(self.data / other.data)

    def mean(self, dim, keepdim):
        return Tensor(self.data.mean(axis=dim, keepdims=keepdim))

    def __getitem__(self, index):
        return Tensor(self.data[index])

    def to(self, device):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.data


class Inputs(dict):
    def to(self, device):
        return self


class Model:
    config = types.SimpleNamespace(projection_dim=2)
    text_projection = audio_projection = staticmethod(lambda x: x)

    @classmethod
    def from_pretrained(cls, name):
        return cls()

    def to(self, device):
        return self

    def eval(self):
        return self

    def get_text_features(self, **kwargs):
        return Tensor([[1, 1]])

    def get_audio_features(self, **kwargs):
        return Tensor([[1, 1]])


class Processor:
    @classmethod
    def from_pretrained(cls, name):
        return cls()

    def __call__(self, text=None, audios=None, **kwargs):
        if text is None and audios is None:
            raise ValueError("You have to specify either text or audios. Both cannot be none.")
        return Inputs(value=Tensor([[1, 1]]))


class ClipProgressTests(unittest.TestCase):
    def test_success_counts_retained_clips_and_cache_and_failure_stay_silent(self):
        torch = types.SimpleNamespace(
            Tensor=Tensor, cuda=types.SimpleNamespace(is_available=lambda: False),
            no_grad=contextlib.nullcontext,
        )
        def duration(path):
            if path == "bad.wav":
                raise ValueError("bad audio")
            return 30 if path == "long.wav" else 1

        def load(path, **kwargs):
            if path == "long.wav" and kwargs["offset"] > 10:
                return np.zeros(explorer.SR // 4), explorer.SR
            return np.zeros(explorer.SR // 2), explorer.SR

        librosa = types.SimpleNamespace(get_duration=duration, load=load)
        transformers = types.SimpleNamespace(ClapModel=Model, ClapProcessor=Processor)
        files = ["short.wav", "long.wav", "cached.wav", "bad.wav", "empty.wav"]
        cache = {"cached.wav": (2, 1, np.array([1, 0], dtype=np.float32))}
        output = io.StringIO()
        with patch.dict(sys.modules, torch=torch, librosa=librosa, transformers=transformers), \
                patch.object(explorer, "inspect", return_value=(1, 2)), \
                patch.object(explorer, "save_cache"), \
                patch.object(explorer, "_decode_to_wav", return_value=None), \
                patch.object(explorer.shutil, "which", return_value="ffmpeg"), \
                patch.object(explorer, "CLIP_COUNT", 3), \
                contextlib.redirect_stdout(output):
            # Empty tracks have no retained clips.
            librosa.get_duration = lambda path: 0 if path == "empty.wav" else duration(path)
            paths, _, _, added = explorer._compute_embeddings(files, ["prompt"], cache)

        text = output.getvalue()
        self.assertIn("[1/5] short.wav (00:00:01) [1 clips analyzed]", text)
        self.assertIn("[2/5] long.wav (00:00:30) [2 clips analyzed]", text)
        self.assertEqual(text.count("clips analyzed]"), 2)
        self.assertIn("Skipped: bad.wav bad audio", text)
        self.assertIn("Embedded 2 new tracks, 1 from cache", text)
        self.assertEqual(paths, files[:3])
        self.assertEqual(added, {"short.wav", "long.wav"})


if __name__ == "__main__":
    unittest.main()
