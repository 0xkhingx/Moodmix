"""Text emotion model: TF-IDF/LR + GoEmotions RoBERTa (ONNX), fused by a stacker.

Why a combination: the TF-IDF/LR model is very strong on the dair-ai "i feel…"
style it was trained on but has no neutral/disgust classes and collapses on
general text; GoEmotions RoBERTa handles neutral, disgust, negation and
everyday text but is weaker on the dair-ai style. A small logistic-regression
stacker, fit on held-out validation data from both domains, learns how much to
trust each. See src/train_text_combiner.py and models/manifest.json.

Falls back to TF-IDF/LR alone if the GoEmotions files or the stacker are
missing (e.g. scripts/fetch_models.py was not run).

Serving reads models/text_models.npz and runs TF-IDF + both logistic
regressions in numpy, so the API image doesn't need scikit-learn/scipy
(~140 MB of RAM). The .pkl files stay the training source of truth:
regenerate the .npz with scripts/export_text_models.py after retraining.
"""

import json
import logging
import re
from collections import Counter
from pathlib import Path

import numpy as np

from src.features import clean_text

log = logging.getLogger("moodmix.text_model")

BASE_DIR = Path(__file__).resolve().parent.parent
MODELS_DIR = BASE_DIR / "models"
LR_PATH = MODELS_DIR / "text_mood_pipeline.pkl"
GOEMO_DIR = MODELS_DIR / "goemotions"
COMBINER_PATH = MODELS_DIR / "text_combiner.pkl"
NPZ_PATH = MODELS_DIR / "text_models.npz"

MOODS = ["happy", "sad", "angry", "calm", "fearful", "surprised", "disgusted"]

# GoEmotions' 28 labels grouped into the app's 7 moods (neutral -> calm).
GOEMO_GROUPS = {
    "happy": ["admiration", "amusement", "approval", "caring", "excitement", "gratitude",
              "joy", "love", "optimism", "pride", "relief", "desire"],
    "sad": ["sadness", "grief", "disappointment", "remorse", "embarrassment"],
    "angry": ["anger", "annoyance", "disapproval"],
    "calm": ["neutral"],
    "fearful": ["fear", "nervousness"],
    "surprised": ["surprise", "realization", "confusion", "curiosity"],
    "disgusted": ["disgust"],
}

MAX_TOKENS = 128


class GoEmotions:
    """Minimal ONNX Runtime + tokenizers runner (no torch/transformers needed)."""

    def __init__(self, model_dir: Path = GOEMO_DIR, threads: int = 2):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        self.labels = [cfg["id2label"][str(i)] for i in range(len(cfg["id2label"]))]
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.enable_cpu_mem_arena = False  # lower peak RAM on small instances
        self.session = ort.InferenceSession(
            str(model_dir / "model_quantized.onnx"), so, providers=["CPUExecutionProvider"]
        )
        self.group_idx = {m: [self.labels.index(l) for l in GOEMO_GROUPS[m]] for m in MOODS}

    def sigmoid(self, text: str) -> np.ndarray:
        """Per-label sigmoid scores (multi-label model), shape (28,)."""
        enc = self.tokenizer.encode(text)
        feeds = {
            "input_ids": np.array([enc.ids], dtype=np.int64),
            "attention_mask": np.array([enc.attention_mask], dtype=np.int64),
        }
        logits = self.session.run(None, feeds)[0][0]
        return 1.0 / (1.0 + np.exp(-logits))

    def moods(self, sig: np.ndarray) -> np.ndarray:
        agg = np.array([sig[self.group_idx[m]].max() for m in MOODS])
        return agg / agg.sum()


def stack_features(lr_probs: np.ndarray, goemo_sig: np.ndarray) -> np.ndarray:
    """Stacker input: log-probs from LR (5) and log-sigmoids from GoEmotions (28)."""
    return np.hstack([np.log(lr_probs + 1e-6), np.log(goemo_sig + 1e-6)])


class Tfidf:
    """sklearn TfidfVectorizer.transform for the settings we train with:
    word analyzer, lowercase, token_pattern \\b\\w\\w+\\b, ngram_range (1, 2), l2 norm."""

    _token = re.compile(r"(?u)\b\w\w+\b")

    def __init__(self, terms, idf):
        self.index = {t: i for i, t in enumerate(terms)}
        self.idf = idf

    def transform(self, texts):
        out = np.zeros((len(texts), len(self.idf)))
        for row, text in enumerate(texts):
            toks = self._token.findall(text.lower())
            counts = Counter(toks + [f"{a} {b}" for a, b in zip(toks, toks[1:])])
            for term, n in counts.items():
                if term in self.index:
                    out[row, self.index[term]] = n
        out *= self.idf
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        return out / np.where(norms == 0, 1, norms)


class Softmax:
    """Multinomial sklearn LogisticRegression.predict_proba."""

    def __init__(self, coef, intercept, classes):
        self.coef, self.intercept, self.classes_ = coef, intercept, classes

    def predict_proba(self, X):
        z = np.asarray(X) @ self.coef.T + self.intercept
        e = np.exp(z - z.max(axis=1, keepdims=True))
        return e / e.sum(axis=1, keepdims=True)


class TextEmotionModel:
    def __init__(self):
        npz = np.load(NPZ_PATH, allow_pickle=False)
        self.vectorizer = Tfidf(npz["tfidf_terms"].tolist(), npz["tfidf_idf"])
        self.lr = Softmax(npz["lr_coef"], npz["lr_intercept"], npz["lr_classes"])
        self.lr_labels = npz["lr_labels"].tolist()

        self.goemo = None
        self.stacker = None
        try:
            self.goemo = GoEmotions()
            self.stacker = Softmax(npz["stacker_coef"], npz["stacker_intercept"], npz["stacker_classes"].tolist())
            self._order = [list(self.stacker.classes_).index(m) for m in MOODS]
            self.labels = list(MOODS)
            self.mode = "ensemble"
        except Exception as e:  # missing files -> degrade gracefully
            log.warning("Text ensemble unavailable (%s); using TF-IDF/LR only", e)
            self.goemo = self.stacker = None
            self.labels = list(self.lr_labels)
            self.mode = "lr"

    def lr_probs(self, text: str) -> np.ndarray:
        return self.lr.predict_proba(self.vectorizer.transform([clean_text(text)]))[0]

    def predict_proba(self, text: str) -> np.ndarray:
        """Probabilities aligned with self.labels."""
        lr_p = self.lr_probs(text)
        if self.mode != "ensemble":
            return lr_p
        sig = self.goemo.sigmoid(text)
        x = stack_features(lr_p, sig)[None, :]
        return self.stacker.predict_proba(x)[0][self._order]
