"""Synthetic secrets planted into fixtures at test time.

They're assembled at runtime (never stored literally in the repo) so secret scanners on push
don't flag the fixtures, and so no real credential can ever end up in a test.
"""

import hashlib
import string

_ALPHA = string.ascii_letters + string.digits


def _tok(seed: str, n: int, alphabet: str = _ALPHA) -> str:
    out, i = [], 0
    while len(out) < n:
        h = hashlib.sha256(f"{seed}:{i}".encode()).digest()
        out.extend(alphabet[b % len(alphabet)] for b in h)
        i += 1
    return "".join(out[:n])


def _luhn_complete(prefix: str, length: int) -> str:
    body = prefix + "0" * (length - len(prefix) - 1)
    for d in range(10):
        cand = body + str(d)
        total = 0
        for i, ch in enumerate(reversed(cand)):
            x = int(ch)
            if i % 2 == 1:
                x *= 2
                x -= 9 if x > 9 else 0
            total += x
        if total % 10 == 0:
            return cand
    raise AssertionError


UP = string.ascii_uppercase + string.digits
SECRETS = {
    "ANTHROPIC_KEY": "sk-" + "ant-api03-" + _tok("anth", 40),
    "OPENAI_KEY": "sk-" + "proj-" + _tok("oai", 48),
    "GITHUB_TOKEN": "gh" + "p_" + _tok("gh", 36),
    "GITHUB_PAT": "github" + "_pat_" + _tok("ghpat", 60),
    "AWS_KEY": "AKIA" + _tok("aws", 16, UP),
    "AWS_SECRET": _tok("awss", 40, _ALPHA + "/+"),
    "STRIPE_KEY": "sk" + "_live_" + _tok("stripe", 24),
    "SLACK_TOKEN": "xox" + "b-" + _tok("sl1", 12, string.digits) + "-" + _tok("sl2", 24),
    "GOOGLE_KEY": "AI" + "za" + _tok("goog", 35),
    "VERCEL_TOKEN": "vcp" + "_" + _tok("vercel", 32),
    "NEON_KEY": "napi" + "_" + _tok("neon", 48),
    "JWT": "eyJ" + _tok("j1", 20) + ".eyJ" + _tok("j2", 30) + "." + _tok("j3", 30),
    "BEARER": _tok("bearer", 32),
    "DB_PASSWORD": "pw" + _tok("dbpw", 14),
    "ENV_SECRET": _tok("envsec", 28),
    "ENTROPY_BLOB": _tok("entropy", 40),
    "CARD": _luhn_complete("4111", 16),
    "PRIVATE_EMAIL": "jane.private" + "@" + "gmailx.com",
    "PRIVATE_PHONE": "+1 (415) 555-" + "0199",
}

PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(_tok(f"pem{i}", 64, _ALPHA + "+/") for i in range(4))
    + "\n-----END RSA PRIVATE KEY-----"
)  # fmt: skip
SECRETS["PEM_BODY_LINE"] = PEM.splitlines()[1]


def fill(text: str, base=None) -> str:
    """Substitute {{SECRET}}, {{PEM}} and {{T:<minutes>}} (ISO time = base + minutes)."""
    import re
    from datetime import UTC, datetime, timedelta

    base = base or (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0)
    text = re.sub(
        r"\{\{T:(-?\d+)\}\}",
        lambda m: (base + timedelta(minutes=int(m.group(1)))).isoformat().replace("+00:00", "Z"),
        text,
    )
    for k, v in SECRETS.items():
        text = text.replace("{{" + k + "}}", v)
    return text.replace("{{PEM}}", PEM.replace("\n", "\\n"))


def must_not_survive() -> list[str]:
    """Values that must never appear anywhere under ~/.evolve/ after ingest."""
    return list(SECRETS.values())
