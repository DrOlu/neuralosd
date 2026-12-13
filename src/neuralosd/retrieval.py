"""Local character n-gram reranker (3.11.17).

The selector is strong on a shortlist and weak on the long tail of phrasing.
A deterministic character-trigram TF-IDF index over the probes' own vocabulary is
the cheap second opinion: no model, no network, no training.

`Index.score(question, meta)` is cosine similarity over the tags. The router
adds `embed_alpha * score` to the lexical score; `embed_alpha=0` (the default)
leaves the old scoring byte-identical.
"""
import math
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _grams(text: str) -> Counter:
    out: Counter = Counter()
    for word in re.findall(r"[a-z0-9]+", str(text).lower()):
        padded = f"#{word}#"
        for i in range(len(padded) - 2):
            out[padded[i:i + 3]] += 1
    return out


class Index:
    """One probe's vocabulary as a sparse trigram vector."""

    def __init__(self, metas: Iterable[Any]):
        docs = []
        df: Counter = Counter()
        for meta in metas:
            text = " ".join(
                [meta.name.replace("_", " "), getattr(meta, "description", "") or ""]
                + list(getattr(meta, "triggers", []) or []))
            grams = _grams(text)
            docs.append((meta, grams))
            for gram in grams:
                df[gram] += 1
        n = max(1, len(docs))
        self.idf = {gram: math.log((n + 1) / (count + 1)) + 1
                    for gram, count in df.items()}
        self.docs: List[Tuple[Any, Dict[str, float]]] = []
        for meta, grams in docs:
            vector = {gram: count * self.idf.get(gram, 1.0)
                      for gram, count in grams.items()}
            norm = math.sqrt(sum(v * v for v in vector.values())) or 1.0
            self.docs.append((meta, {g: v / norm for g, v in vector.items()}))

    def score(self, question: str, meta: Optional[Any]) -> float:
        if meta is None:
            return 0.0
        q_grams = _grams(question)
        if not q_grams:
            return 0.0
        q_vec = {gram: count * self.idf.get(gram, 1.0)
                 for gram, count in q_grams.items()}
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        for doc, vector in self.docs:
            if doc.name != meta.name:
                continue
            return sum(q_vec.get(gram, 0.0) * value
                       for gram, value in vector.items()) / q_norm
        return 0.0
