#!/usr/bin/env python3
"""Redaction for evolve.

Every string that ends up under ~/.evolve/ passes through Redactor.redact() first.
Placeholders are typed (``[REDACTED:anthropic_key]``, ``[EMAIL]``, ``[PHONE]``) and a
per-type count is kept so each run can report what it removed.

CLI: ``redact.py [--dry-run] < in.txt > out.txt`` redacts stdin and prints counts to stderr.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

# --- Pattern table -------------------------------------------------------------------------
# Order matters: structural patterns (PEM, connection strings) run before token patterns,
# and specific vendor formats run before the generic entropy fallback.

_FLAGS = re.MULTILINE

_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("pem_block", re.compile(r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    (
        "aws_secret_key",
        re.compile(r"(?i)(?<=aws_secret_access_key)(\s*[=:]\s*[\"']?)[A-Za-z0-9/+=]{40}"),
    ),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("stripe_webhook_secret", re.compile(r"\bwhsec_[A-Za-z0-9]{20,}")),
    ("slack_token", re.compile(r"\bxox[abposre]-[A-Za-z0-9\-]{10,}")),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]+")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("google_oauth", re.compile(r"\b(?:ya29\.[0-9A-Za-z_\-]{20,}|GOCSPX-[A-Za-z0-9_\-]{20,})")),
    ("vercel_token", re.compile(r"\b(?:vercel_|vc[pkiar]_)[A-Za-z0-9_\-]{20,}")),
    ("neon_key", re.compile(r"\bnapi_[A-Za-z0-9]{30,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
]

# scheme://user:password@host -> scheme://[REDACTED:conn_credentials]@host
# A private key whose END line was cut off: redact from BEGIN to the end of the text.
_PEM_UNTERMINATED_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*\Z")
_CONN_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.\-]{1,20}://)([^\s:/@'\"]+:[^\s@'\"]+)@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=\-]{8,})")

_SENSITIVE_NAME = r"(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASS|PWD|CREDENTIALS?|AUTH|DSN|PRIVATE|SALT|COOKIE)"
# Every quantifier here is bounded or unambiguous: redaction runs on multi-megabyte turns.
_ENV_LINE_RE = re.compile(r"^([ \t]{0,8}(?:export[ \t]+)?([A-Z][A-Z0-9_]{0,80})[ \t]{0,3}=[ \t]{0,3})([^\n]{1,4096})$", _FLAGS)
_SENSITIVE_NAME_RE = re.compile(_SENSITIVE_NAME)
# Prose like "password hunter2x9" / "the token is: ab12cd34". The value must contain a digit or
# symbol, so "password reset flow" is left alone.
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|passphrase|passcode|pwd|api[ _-]?key|access[ _-]?key|secret[ _-]?key|client[ _-]?secret"
    r"|secret|token|auth[ _-]?token|access[ _-]?token|credential)\b"
    # separators: `password is x`, `token: x`, `"api_key": "x"`, `secret='x'`
    r"([ \t]{0,3}[\"'`]?[ \t]{0,3}(?:is|was|=|:)?[ \t]{0,3}[\"'`]?[ \t]{0,3})"
    r"(?=[^\s\"'`]*[\d!@#$%^&*])([^\s\"'`\[\]]{6,})"
)
# Long hex next to a secret-ish word is a key, whatever its entropy (hex tops out at 4.0 bits).
_HEX_SECRET_RE = re.compile(
    r"(?i)(\b(?:key|token|secret|auth|bearer|password|credential|signature|api)[\w\-]{0,20}[\"'`]?[ \t]{0,3}[:=]?[ \t]{0,3}[\"'`]?)"
    r"([0-9a-f]{32,})\b"
)

_EMAIL_RE = re.compile(r"(?<![\w.+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")
# Phone: needs a leading + or at least one separator/parenthesis so bare IDs and epoch
# timestamps never match.
_PHONE_RE = re.compile(
    r"(?<![\w+])(?:"
    r"\+\d{1,3}[\s.\-]?\(?\d{1,4}\)?(?:[\s.\-]?\d{2,4}){2,4}"
    r"|\(\d{3}\)\s?\d{3}[\s.\-]\d{4}"
    r"|\d{3}[.\-\s]\d{3}[.\-\s]\d{4}"
    r")(?![\w])"
)
_CARD_RE = re.compile(r"(?<![\w\-])(?:\d[ \-]?){12,18}\d(?![\w\-])")
# Card IIN prefixes (Visa, Mastercard, Amex, Discover, Diners, JCB, UnionPay, Maestro).
_CARD_PREFIX_RE = re.compile(r"^(?:4|5[1-5]|2[2-7]|3[47]|3[0689]|6(?:011|5|4[4-9]|2)|35|5[06-8]|6)")

_ENTROPY_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+=_\-])[A-Za-z0-9+=_\-]{25,}(?![A-Za-z0-9+=_\-])")
# Base64 can contain '/', which the candidate above splits on. Second pass over slash-bearing
# tokens, minus anything path-shaped.
_B64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/=_\-.~])[A-Za-z0-9+=_\-]+/[A-Za-z0-9+/=_\-]{10,}(?![A-Za-z0-9+/=_\-.])")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Long IDs that are not secrets: prefixed IDs (session_01…, toolu_…), run IDs with a
# 20261121T103000Z stamp, tokens built around a UUID, and hyphenated word slugs (ep-shiny-bird-123).
_ID_PREFIX_RE = re.compile(
    r"^(?:session|toolu|srvtoolu|msg|req|call|run|resp|thread|turn|file|dpl|prj|team|evt|item|br|ep|chatcmpl)[_\-]"
)
_RUNID_RE = re.compile(r"\d{8}T\d{6}Z")
_EMBEDDED_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_WORD_SEG_RE = re.compile(r"[a-z]+|[A-Z][a-z]+|[A-Z]+|\d{1,8}")


def looks_like_identifier(s: str, min_len: int = 25) -> bool:
    if _ID_PREFIX_RE.match(s) or _RUNID_RE.search(s):
        return True
    if re.fullmatch(r"(?:[A-Z][a-z]+|[a-z]+)+\d{0,4}", s):  # CamelCase / camelCase names
        return True
    rest = _EMBEDDED_UUID_RE.sub("", s)
    if rest != s and len(rest.strip("-_")) < min_len:
        return True
    segs = [g for g in re.split(r"[-_]", s) if g]
    if len(segs) >= 3 and max(map(len, segs)) <= 20:
        wordy = sum(1 for g in segs if _WORD_SEG_RE.fullmatch(g))
        if wordy * 2 > len(segs):
            return True
    return False


_PLACEHOLDER_RE = re.compile(r"\[(?:REDACTED:[a-z_]+|EMAIL|PHONE)\]")

DEFAULT_EMAIL_ALLOW = {"git@github.com", "noreply@anthropic.com", "noreply@github.com"}
DEFAULT_EMAIL_DOMAIN_ALLOW = {"users.noreply.github.com", "example.com", "example.org"}


def shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


@dataclass
class Redactor:
    email_allow: Iterable[str] = ()
    email_domain_allow: Iterable[str] = ()
    phone_allow: Iterable[str] = ()
    entropy_threshold: float = 4.0
    entropy_min_len: int = 25  # "length over 24"
    counts: Counter = field(default_factory=Counter)

    def __post_init__(self) -> None:
        self._emails = {e.lower() for e in self.email_allow} | DEFAULT_EMAIL_ALLOW
        self._domains = {d.lower() for d in self.email_domain_allow} | DEFAULT_EMAIL_DOMAIN_ALLOW
        self._phones = {_digits(p)[-10:] for p in self.phone_allow if _digits(p)}
        self._cache: dict = {}

    @classmethod
    def from_config(cls, cfg: dict) -> Redactor:
        allow = (cfg or {}).get("allowlist", {}) or {}
        return cls(
            email_allow=allow.get("emails", []) or [],
            email_domain_allow=allow.get("email_domains", []) or [],
            phone_allow=allow.get("phones", []) or [],
        )

    # -- public API ---------------------------------------------------------------------
    def redact(self, text: str | None, *, tool_output: bool = False) -> str | None:
        """Redact one string. Identical inputs (automations re-send the same prompt thousands of
        times) are served from a per-instance cache, with their counts replayed."""
        if not text:
            return text
        key = (text, tool_output)
        hit = self._cache.get(key)
        if hit is not None:
            out, delta = hit
            self.counts.update(delta)
            return out
        before = Counter(self.counts)
        out = self._redact(text, tool_output=tool_output)
        if len(self._cache) < 2_000:  # bounded memory; repeats are what matter
            self._cache[key] = (out, Counter(self.counts) - before)
        return out

    def _redact(self, text: str, *, tool_output: bool) -> str:
        t = text
        t = self._sub("pem_block", _TOKEN_PATTERNS[0][1], t)
        t = self._sub("pem_block", _PEM_UNTERMINATED_RE, t)
        t = self._conn(t)
        for name, pat in _TOKEN_PATTERNS[1:]:
            t = self._sub(name, pat, t)
        t = self._bearer(t)
        t = self._env_lines(t)
        t = self._inline(t)
        t = self._hex_secrets(t)
        t = self._cards(t)
        t = self._emails_sub(t)
        t = self._phones_sub(t)
        t = self._b64_slash(t)
        t = self._entropy(t, tool_output=tool_output)
        return t

    def redact_obj(self, obj, *, tool_output: bool = False):
        """Recursively redact every string inside a JSON-like structure."""
        if isinstance(obj, str):
            return self.redact(obj, tool_output=tool_output)
        if isinstance(obj, list):
            return [self.redact_obj(v, tool_output=tool_output) for v in obj]
        if isinstance(obj, dict):
            return {k: self.redact_obj(v, tool_output=tool_output) for k, v in obj.items()}
        return obj

    # -- helpers ------------------------------------------------------------------------
    def _sub(self, name: str, pat: re.Pattern[str], t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            self.counts[name] += 1
            # aws_secret_key keeps its "= " separator group
            prefix = m.group(1) if pat.groups else ""
            return f"{prefix}[REDACTED:{name}]"

        return pat.sub(rep, t)

    def _conn(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            self.counts["conn_credentials"] += 1
            return f"{m.group(1)}[REDACTED:conn_credentials]@"

        return _CONN_RE.sub(rep, t)

    def _bearer(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            if _PLACEHOLDER_RE.match(m.group(2)) or m.group(2).startswith("[REDACTED"):
                return m.group(0)
            self.counts["bearer_token"] += 1
            return f"{m.group(1)}[REDACTED:bearer_token]"

        return _BEARER_RE.sub(rep, t)

    def _env_lines(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            name, raw = m.group(2), m.group(3).rstrip()
            q = raw[0] if len(raw) > 1 and raw[0] in "'\"" and raw.endswith(raw[0]) else ""
            value = raw[1:-1] if q else raw
            if not value or "[REDACTED" in value or value.startswith("#"):
                return m.group(0)
            if not q and any(c in value for c in "\"' "):  # prose or shell, not a .env value
                return m.group(0)
            sensitive = bool(_SENSITIVE_NAME_RE.search(name))
            secretish = len(value) >= 16 and re.search(r"\d", value) and re.search(r"[A-Za-z]", value)
            secretish = secretish and " " not in value and "/" not in value
            if not (sensitive or secretish):
                return m.group(0)
            self.counts["env_value"] += 1
            return f"{m.group(1)}{q}[REDACTED:env_value]{q}"

        return _ENV_LINE_RE.sub(rep, t)

    def _inline(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            self.counts["inline_secret"] += 1
            return f"{m.group(1)}{m.group(2)}[REDACTED:inline_secret]"

        return _INLINE_SECRET_RE.sub(rep, t)

    def _hex_secrets(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            self.counts["hex_secret"] += 1
            return f"{m.group(1)}[REDACTED:hex_secret]"

        return _HEX_SECRET_RE.sub(rep, t)

    def _b64_slash(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            s = m.group(0)
            segs = [g for g in s.split("/") if g]
            # path-shaped: most segments are words / slugs (src/app/page, owner/repo-name)
            wordy = sum(1 for g in segs if looks_like_identifier(g, 10**6) or re.fullmatch(r"[A-Za-z][a-z]*(?:[-_][a-z0-9]+)*", g))
            if wordy * 2 >= len(segs) or len(s.replace("/", "")) < self.entropy_min_len:
                return s
            if not (re.search(r"\d", s) and re.search(r"[A-Za-z]", s)) or shannon_entropy(s) <= self.entropy_threshold:
                return s
            self.counts["high_entropy"] += 1
            return "[REDACTED:high_entropy]"

        return _B64_CANDIDATE_RE.sub(rep, t)

    def _cards(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            d = _digits(m.group(0))
            if 13 <= len(d) <= 19 and _CARD_PREFIX_RE.match(d) and luhn_ok(d):
                self.counts["card_number"] += 1
                return "[REDACTED:card_number]"
            return m.group(0)

        return _CARD_RE.sub(rep, t)

    def _emails_sub(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            e = m.group(0).lower()
            if e in self._emails or e.split("@", 1)[1] in self._domains:
                return m.group(0)
            self.counts["email"] += 1
            return "[EMAIL]"

        return _EMAIL_RE.sub(rep, t)

    def _phones_sub(self, t: str) -> str:
        def rep(m: re.Match[str]) -> str:
            d = _digits(m.group(0))
            if len(d) < 10 or len(d) > 15:
                return m.group(0)
            if d[-10:] in self._phones:
                return m.group(0)
            self.counts["phone"] += 1
            return "[PHONE]"

        return _PHONE_RE.sub(rep, t)

    def _entropy(self, t: str, *, tool_output: bool) -> str:
        def rep(m: re.Match[str]) -> str:
            s = m.group(0)
            if len(s) < self.entropy_min_len:
                return s
            if _GIT_SHA_RE.match(s) or _UUID_RE.match(s):
                return s
            if looks_like_identifier(s, self.entropy_min_len):
                return s
            # Must look like a token: digits mixed with letters.
            if not (re.search(r"\d", s) and re.search(r"[A-Za-z]", s)):
                return s
            if shannon_entropy(s) <= self.entropy_threshold:
                return s
            self.counts["high_entropy"] += 1
            return "[REDACTED:high_entropy]"

        return _ENTROPY_CANDIDATE_RE.sub(rep, t)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print counts only, no redacted output")
    ap.add_argument("--config", help="path to config.yaml (for allowlists)")
    args = ap.parse_args(argv)
    cfg = {}
    if args.config:
        from evolve_config import load_config

        cfg = load_config(args.config)
    r = Redactor.from_config(cfg)
    out = r.redact(sys.stdin.read()) or ""
    if not args.dry_run:
        sys.stdout.write(out)
    for k, v in sorted(r.counts.items()):
        print(f"{k}\t{v}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
