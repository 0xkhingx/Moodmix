"""The numpy DSP in src/features.py must match the librosa calls the model was trained with."""
import numpy as np
import pytest

from src import features as F

librosa = pytest.importorskip("librosa")

rng = np.random.default_rng(0)
# speech-like: tone bursts with silence on both sides, plus noise
t = np.arange(F.SR * 3) / F.SR
SIGNAL = (np.sin(2 * np.pi * 220 * t) * (np.abs(t - 1.5) < 0.8) + 0.01 * rng.standard_normal(t.size)).astype(np.float32)


@pytest.mark.parametrize("n", [500, 4000, F.SR * 3])
def test_melspectrogram_matches(n):
    y = SIGNAL[:n]
    ref = librosa.feature.melspectrogram(y=y, sr=F.SR, n_mels=F.N_MELS, hop_length=F.HOP_LENGTH, n_fft=F.N_FFT)
    ours = F.melspectrogram(y)
    assert ours.shape == ref.shape
    np.testing.assert_allclose(F.power_to_db(ours, ref=np.max), librosa.power_to_db(ref, ref=np.max), atol=1e-3)


def test_mel_from_array_matches_librosa_pipeline():
    ref = librosa.power_to_db(
        librosa.feature.melspectrogram(y=SIGNAL, sr=F.SR, n_mels=F.N_MELS, hop_length=F.HOP_LENGTH, n_fft=F.N_FFT),
        ref=np.max,
    )
    ref = np.pad(ref, ((0, 0), (0, F.TARGET_FRAMES - ref.shape[1]))).astype(np.float32)
    ref = (ref - ref.mean()) / (ref.std() + 1e-8)
    np.testing.assert_allclose(F.mel_from_array(SIGNAL)[..., 0], ref, atol=1e-3)


def test_trim_matches():
    assert F.trim(SIGNAL, top_db=30)[1] == tuple(int(i) for i in librosa.effects.trim(SIGNAL, top_db=30)[1])
    silent = np.zeros(1000, np.float32)
    assert F.trim(silent, top_db=30)[1] == tuple(int(i) for i in librosa.effects.trim(silent, top_db=30)[1])


def test_load_audio_matches(tmp_path):
    import soundfile as sf

    stereo = np.stack([SIGNAL, SIGNAL * 0.5], axis=1)
    path = tmp_path / "x.wav"
    sf.write(path, stereo, 44100)
    np.testing.assert_allclose(F.load_audio(path), librosa.load(path, sr=F.SR)[0], atol=1e-5)


def test_long_upload_is_capped(tmp_path):
    import soundfile as sf

    path = tmp_path / "long.wav"
    sf.write(path, np.zeros(F.SR * (F.MAX_DECODE_SECONDS + 20), np.float32), F.SR)
    assert F.load_audio(path).size == F.SR * F.MAX_DECODE_SECONDS


def test_browser_webm_decodes_via_ffmpeg(tmp_path):
    """Chrome uploads webm/opus, which soundfile can't read: the ffmpeg path must work."""
    import shutil
    import subprocess

    import soundfile as sf

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    wav, webm = tmp_path / "a.wav", tmp_path / "a.webm"
    sf.write(wav, SIGNAL, F.SR)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-c:a", "libopus", str(webm)], check=True)
    y = F.load_audio(webm)
    assert y.dtype == np.float32 and abs(y.size - SIGNAL.size) < F.SR * 0.1
    assert np.corrcoef(y[: SIGNAL.size // 2], SIGNAL[: SIGNAL.size // 2])[0, 1] > 0.9
