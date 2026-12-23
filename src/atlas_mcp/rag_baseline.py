"""零外部依赖的中文/英文混合 BM25 轻量文档切片检索器（Arm B 普通 RAG 基线）。"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import List, Tuple

from atlas_mcp.paths import DEFAULT_DOCS_PATH

TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]{2}|[\u4e00-\u9fff]")


def _tokenize(text: str) -> List[str]:
    lowered = text.lower()
    tokens: List[str] = []
    for match in re.finditer(r"[a-zA-Z0-9_]+", lowered):
        tokens.append(match.group(0))
    # 中文按单字 + 二元切片，避免依赖 jieba
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", lowered)
    for run in cjk_runs:
        for ch in run:
            tokens.append(ch)
        for idx in range(len(run) - 1):
            tokens.append(run[idx : idx + 2])
    return tokens


class SimpleRAGRetriever:
    """按 Markdown 二级标题切片并用 BM25 召回 Top-K 片段。"""

    def __init__(self, docs_path: Path | None = None) -> None:
        path = Path(docs_path) if docs_path else DEFAULT_DOCS_PATH
        raw = path.read_text(encoding="utf-8")
        parts = re.split(r"\n(?=##\s+)", raw)
        self.chunks: List[str] = [p.strip() for p in parts if p.strip()]
        self._doc_tfs = [Counter(_tokenize(chunk)) for chunk in self.chunks]
        self._doc_lens = [sum(tf.values()) or 1 for tf in self._doc_tfs]
        self._avg_dl = sum(self._doc_lens) / max(1, len(self._doc_lens))
        self._df: Counter[str] = Counter()
        for tf in self._doc_tfs:
            for term in tf:
                self._df[term] += 1

    def retrieve(self, query: str, top_k: int = 3) -> List[str]:
        q_tokens = _tokenize(query)
        n_docs = len(self.chunks)
        scores: List[Tuple[float, int]] = []
        k1 = 1.5
        b = 0.75
        for idx, tf in enumerate(self._doc_tfs):
            dl = self._doc_lens[idx]
            score = 0.0
            for term in q_tokens:
                if term not in tf:
                    continue
                freq = tf[term]
                df = self._df[term]
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = freq + k1 * (1.0 - b + b * dl / self._avg_dl)
                score += idf * (freq * (k1 + 1.0)) / denom
            scores.append((score, idx))
        scores.sort(key=lambda pair: pair[0], reverse=True)
        return [self.chunks[idx] for score, idx in scores[:top_k] if score > 0]
