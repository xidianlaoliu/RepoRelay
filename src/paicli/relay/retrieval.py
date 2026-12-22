"""Rank only an already scoped, current snapshot. Never persist queries or vectors."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# Adapted from CodePilot's local BGE encoder. No remote model loading or project imports.
_WEIGHTS_SHA256 = "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"
_VOCAB_SHA256 = "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"
_MIN_COSINE = 0.42  # Initial local heuristic for this pinned model, not a probability.
_STOP = frozenset(
    [
        "a",
        "an",
        "the",
        "is",
        "of",
        "in",
        "to",
        "do",
        "we",
        "how",
        "this",
        "project",
        "项目",
        "当前",
        "这个",
        "如何",
        "怎么",
        "什么",
    ]
)


@dataclass(frozen=True, slots=True)
class Hit:
    key: str
    lexical_rank: int | None
    semantic_rank: int | None
    score: float


def _terms(text: str) -> list[str]:
    words = []
    for part in re.findall(
        r"[a-z0-9]+|[\u3400-\u9fff]+", unicodedata.normalize("NFKC", text).lower()
    ):
        if part.isascii():
            words.append(part)
        else:
            # Overlapping pairs match substrings without a Chinese dictionary.
            words.extend(part[i : i + 2] for i in range(len(part) - 1))
    return [word for word in words if word not in _STOP]


def _lexical(terms: list[str], documents: dict[str, str]) -> list[str]:
    match = " OR ".join(f'"{term}"' for term in dict.fromkeys(terms))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE corpus USING fts5(id UNINDEXED, body)")
        db.executemany(
            "INSERT INTO corpus(id, body) VALUES (?, ?)",
            ((key, " ".join(_terms(text))) for key, text in documents.items()),
        )
        rows = db.execute(
            "SELECT id FROM corpus WHERE corpus MATCH ? ORDER BY bm25(corpus), id",
            (match,),
        )
        return [row[0] for row in rows]


@lru_cache(maxsize=1)
def _load(directory: Path):
    weights = directory / "onnx" / "model_quantized.onnx"
    vocab = directory / "tokenizer.json"
    for path, expected in ((weights, _WEIGHTS_SHA256), (vocab, _VOCAB_SHA256)):
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("BGE 权重或词表与指定版本不符")
    import onnxruntime as ort
    from tokenizers import Tokenizer

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(
        str(weights), sess_options=options, providers=["CPUExecutionProvider"]
    )
    tokenizer = Tokenizer.from_file(str(vocab))
    tokenizer.enable_truncation(max_length=512)
    tokenizer.enable_padding()
    return session, tokenizer


def _semantic(query: str, documents: dict[str, str], model_dir: Path) -> list[str]:
    session, tokenizer = _load(model_dir.resolve())
    import numpy as np

    def encode(texts: list[str]):
        batch = tokenizer.encode_batch(texts)
        inputs = {
            "input_ids": np.array([x.ids for x in batch], dtype=np.int64),
            "attention_mask": np.array([x.attention_mask for x in batch], dtype=np.int64),
            "token_type_ids": np.array([x.type_ids for x in batch], dtype=np.int64),
        }
        cls = session.run(None, inputs)[0][:, 0]
        return cls / np.maximum(np.linalg.norm(cls, axis=1, keepdims=True), 1e-10)

    vector = encode(["为这个句子生成表示以用于检索相关文章：" + query])[0]
    keys = sorted(documents)
    scores: dict[str, float] = {}
    for i in range(0, len(keys), 16):
        chunk = keys[i : i + 16]
        similarities = encode([documents[key] for key in chunk]) @ vector
        scores.update((k, float(s)) for k, s in zip(chunk, similarities, strict=True))
    cutoff = max(_MIN_COSINE, max(scores.values()) - 0.05)
    return [k for k in sorted(keys, key=lambda k: -scores[k]) if scores[k] >= cutoff][:5]


def rank(query: str, documents: dict[str, str], *, model_dir: Path | None = None) -> list[Hit]:
    """RRF(k=60) gives one vote per retriever. Scores are comparable only within this run."""
    query = query.strip()[:512]
    terms = _terms(query)
    if not terms or not documents:
        return []
    lexical = _lexical(terms, documents)
    semantic = _semantic(query, documents, model_dir) if model_dir else []
    left = {key: i for i, key in enumerate(lexical, 1)}
    right = {key: i for i, key in enumerate(semantic, 1)}
    hits = []
    for key in left.keys() | right.keys():
        ranks = (left.get(key), right.get(key))
        score = sum(1 / (60 + i) for i in ranks if i is not None)
        hits.append(Hit(key, *ranks, score))
    return sorted(hits, key=lambda h: (-h.score, h.key))
