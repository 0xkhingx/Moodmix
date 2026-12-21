"""Export the sklearn text models to models/text_models.npz for serving.

The API runs TF-IDF + logistic regression in numpy (src/text_model.py) so its
image doesn't need scikit-learn. Re-run after src/train.py or
src/train_text_combiner.py rewrites the .pkl files:

  python scripts/export_text_models.py
"""

import pickle
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.text_model import COMBINER_PATH, LR_PATH, NPZ_PATH  # noqa: E402

pipe = pickle.load(open(LR_PATH, "rb"))
comb = pickle.load(open(COMBINER_PATH, "rb"))
vec, lr, st = pipe["vectorizer"], pipe["model"], comb["model"]

# src/text_model.Tfidf reimplements exactly these settings; refuse anything else.
p = vec.get_params()
assert (p["analyzer"], p["lowercase"], p["ngram_range"], p["norm"], p["sublinear_tf"], p["token_pattern"]) == (
    "word", True, (1, 2), "l2", False, r"(?u)\b\w\w+\b"
), f"unsupported TfidfVectorizer settings: {p}"
assert comb["lr_labels"] == list(pipe["emotions"]), "combiner was fit against a different LR label order"

terms = sorted(vec.vocabulary_, key=vec.vocabulary_.get)
np.savez_compressed(
    NPZ_PATH,
    tfidf_terms=np.array(terms),
    tfidf_idf=vec.idf_,
    lr_coef=lr.coef_, lr_intercept=lr.intercept_, lr_classes=lr.classes_,
    lr_labels=np.array(pipe["emotions"]),
    stacker_coef=st.coef_, stacker_intercept=st.intercept_, stacker_classes=st.classes_,
)
print(f"wrote {NPZ_PATH} ({NPZ_PATH.stat().st_size / 1024:.0f} KB)")
