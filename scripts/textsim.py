"""Local near-duplicate detection: word shingles, MinHash and banded LSH. No embeddings, no network."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'_\-./]*")
_MERSENNE = (1 << 61) - 1
NUM_PERM = 128
BANDS = 32  # 32 bands × 4 rows: pairs at Jaccard 0.6 collide with probability ≈ 0.98


def words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def shingles(text: str | Sequence[str], k: int = 5) -> set[str]:
    w = words(text) if isinstance(text, str) else list(text)
    if len(w) < k:
        return {" ".join(w)} if w else set()
    return {" ".join(w[i : i + k]) for i in range(len(w) - k + 1)}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _h64(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big")


def _perms(n: int) -> list[tuple[int, int]]:
    out = []
    for i in range(n):
        d = hashlib.blake2b(f"evolve-minhash-{i}".encode(), digest_size=16).digest()
        a = int.from_bytes(d[:8], "big") % (_MERSENNE - 1) + 1
        b = int.from_bytes(d[8:], "big") % _MERSENNE
        out.append((a, b))
    return out


_PERMS = _perms(NUM_PERM)


def minhash(sh: Iterable[str]) -> tuple[int, ...]:
    hs = [_h64(s) for s in sh]
    if not hs:
        return tuple([_MERSENNE] * NUM_PERM)
    return tuple(min((a * h + b) % _MERSENNE for h in hs) for a, b in _PERMS)


class _UF:
    def __init__(self):
        self.p: dict = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def cluster(items: dict, threshold: float = 0.6, k: int = 5) -> list[list]:
    """items: {key: text}. Returns clusters (lists of keys, size ≥ 2) whose members are linked by
    exact shingle Jaccard ≥ threshold. LSH finds the candidate pairs; every pair is then verified."""
    uf = _UF()
    sh: dict = {}
    first_of: dict[frozenset, object] = {}
    for key, t in items.items():  # exact duplicates are joined up front, so MinHash runs once per distinct text
        s = shingles(t, k)
        if not s:
            continue
        f = frozenset(s)
        if f in first_of:
            uf.union(first_of[f], key)
            continue
        first_of[f] = key
        sh[key] = s
    rows = NUM_PERM // BANDS
    buckets: dict[tuple, list] = defaultdict(list)
    for key, s in sh.items():
        sig = minhash(s)
        for b in range(BANDS):
            buckets[(b, sig[b * rows : (b + 1) * rows])].append(key)
    seen: set[tuple] = set()
    for members in buckets.values():
        if len(members) < 2 or len(members) > 500:  # a huge bucket means degenerate (near-empty) text
            continue
        for i, a in enumerate(members):
            for b in members[i + 1 :]:
                pair = (a, b) if str(a) < str(b) else (b, a)
                if pair in seen:
                    continue
                seen.add(pair)
                if jaccard(sh[a], sh[b]) >= threshold:
                    uf.union(a, b)
    groups: dict = defaultdict(list)
    for key in items:
        if key in uf.p or key in sh:
            groups[uf.find(key)].append(key)
    return [g for g in groups.values() if len(g) > 1]
