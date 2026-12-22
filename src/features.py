"""Feature extraction shared by training (preprocess.py) and serving (predict.py).

Keeping a single implementation guarantees the model sees identically
processed inputs at train and inference time.

The DSP below is a numpy port of the librosa calls the model was trained
with (melspectrogram, power_to_db, effects.trim, load), so the serving image
doesn't need librosa + numba + llvmlite (~150 MB). tests/test_features.py
checks it against librosa whenever librosa is installed.
"""

import re
import shutil
import string
import subprocess
from functools import lru_cache

import numpy as np
import soundfile as sf
import soxr

SR = 16000
N_MELS = 128
HOP_LENGTH = 512
N_FFT = 2048
TARGET_FRAMES = 128

_PUNCT_RE = re.compile(f"[{re.escape(string.punctuation)}]")
_DIGITS_RE = re.compile(r"\d+")
_SPACE_RE = re.compile(r"\s+")


def resample(y, orig_sr, target_sr=SR):
    """Same resampler librosa uses by default (soxr_hq)."""
    if orig_sr == target_sr:
        return np.asarray(y, dtype=np.float32)
    return soxr.resample(np.asarray(y, dtype=np.float32), orig_sr, target_sr, quality="HQ")


def _frames(y, frame_length, hop_length):
    """Centered, zero-padded frames, shape (n_frames, frame_length)."""
    y = np.pad(np.asarray(y, dtype=np.float32), frame_length // 2, mode="constant")
    if y.size < frame_length:
        y = np.pad(y, (0, frame_length - y.size))
    return np.lib.stride_tricks.sliding_window_view(y, frame_length)[::hop_length]


def _hz_to_mel(f):
    f = np.asarray(f, dtype=np.float64)
    mel = f / (200.0 / 3)
    logstep = np.log(6.4) / 27.0
    return np.where(f >= 1000.0, 15.0 + np.log(np.maximum(f, 1e-10) / 1000.0) / logstep, mel)


def _mel_to_hz(m):
    m = np.asarray(m, dtype=np.float64)
    logstep = np.log(6.4) / 27.0
    return np.where(m >= 15.0, 1000.0 * np.exp(logstep * (m - 15.0)), m * (200.0 / 3))


@lru_cache(maxsize=4)
def _mel_basis(sr, n_fft, n_mels):
    """Slaney-style, slaney-normalized filterbank (librosa.filters.mel defaults)."""
    fftfreqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    mel_f = _mel_to_hz(np.linspace(_hz_to_mel(0.0), _hz_to_mel(sr / 2.0), n_mels + 2))
    fdiff = np.diff(mel_f)
    ramps = np.subtract.outer(mel_f, fftfreqs)
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    weights = np.maximum(0, np.minimum(lower, upper))
    weights *= (2.0 / (mel_f[2:] - mel_f[:-2]))[:, None]
    return weights.astype(np.float32)


def melspectrogram(y, sr=SR, n_fft=N_FFT, hop_length=HOP_LENGTH, n_mels=N_MELS):
    """Power mel spectrogram, shape (n_mels, n_frames)."""
    window = np.hanning(n_fft + 1)[:-1].astype(np.float32)  # periodic Hann
    spec = np.abs(np.fft.rfft(_frames(y, n_fft, hop_length) * window, axis=1)) ** 2
    return _mel_basis(sr, n_fft, n_mels) @ spec.T.astype(np.float32)


def power_to_db(S, ref=1.0, amin=1e-10, top_db=80.0):
    S = np.asarray(S)
    ref_value = ref(S) if callable(ref) else ref
    db = 10.0 * np.log10(np.maximum(amin, S)) - 10.0 * np.log10(np.maximum(amin, ref_value))
    if top_db is not None:
        db = np.maximum(db, db.max() - top_db)
    return db


def trim(y, top_db=60, frame_length=2048, hop_length=512):
    """Strip leading/trailing silence (librosa.effects.trim). Returns (trimmed, (start, end))."""
    y = np.asarray(y)
    mse = np.mean(np.abs(_frames(y, frame_length, hop_length)) ** 2, axis=1)
    nonsilent = np.flatnonzero(power_to_db(mse, ref=np.max, top_db=None) > -top_db)
    if nonsilent.size == 0:
        return y[0:0], (0, 0)
    start = int(nonsilent[0] * hop_length)
    end = min(y.size, int((nonsilent[-1] + 1) * hop_length))
    return y[start:end], (start, end)


MAX_DECODE_SECONDS = 30  # the app records 8 s; never decode more (a 10 MB file can hold ~40 min)


def load_audio(path, sr=SR, max_seconds=MAX_DECODE_SECONDS):
    """Decode the first `max_seconds` of any audio file to mono float32 at `sr`.

    soundfile covers wav/flac/ogg; browser recordings (webm/opus, mp4/aac)
    fall back to the ffmpeg binary, as librosa's audioread fallback did.
    """
    try:
        with sf.SoundFile(path) as f:
            y = f.read(frames=int(max_seconds * f.samplerate), dtype="float32", always_2d=True)
            return resample(y.mean(axis=1), f.samplerate, sr)
    except Exception:
        if not shutil.which("ffmpeg"):
            raise
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-t", str(max_seconds),
         "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"],
        capture_output=True, timeout=60, check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def mel_from_array(audio_data, sr=SR):
    """Return a normalized (N_MELS, TARGET_FRAMES, 3) log-mel spectrogram."""
    if sr != SR:
        audio_data = resample(audio_data, sr, SR)
    mel_spec_db = power_to_db(melspectrogram(audio_data), ref=np.max)
    if mel_spec_db.shape[1] < TARGET_FRAMES:
        pad_width = TARGET_FRAMES - mel_spec_db.shape[1]
        mel_spec_db = np.pad(mel_spec_db, ((0, 0), (0, pad_width)), mode="constant")
    else:
        mel_spec_db = mel_spec_db[:, :TARGET_FRAMES]
    mel_spec_db = mel_spec_db.astype(np.float32)
    mel_spec_db = (mel_spec_db - mel_spec_db.mean()) / (mel_spec_db.std() + 1e-8)
    return np.stack([mel_spec_db] * 3, axis=-1)


def mel_from_file(file_path):
    return mel_from_array(load_audio(file_path), SR)


def clean_text(text):
    text = text.lower()
    text = _PUNCT_RE.sub(" ", text)
    text = _DIGITS_RE.sub("", text)
    return _SPACE_RE.sub(" ", text).strip()
