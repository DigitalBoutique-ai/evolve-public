import pytest
from planted import PEM, SECRETS
from redact import Redactor, luhn_ok, shannon_entropy


@pytest.fixture
def r():
    return Redactor(email_allow=["me@ourteam.dev"], phone_allow=["+1 310 555 0123"])


@pytest.mark.parametrize(
    "key,kind",
    [
        ("ANTHROPIC_KEY", "anthropic_key"),
        ("OPENAI_KEY", "openai_key"),
        ("GITHUB_TOKEN", "github_token"),
        ("GITHUB_PAT", "github_token"),
        ("AWS_KEY", "aws_access_key"),
        ("STRIPE_KEY", "stripe_key"),
        ("SLACK_TOKEN", "slack_token"),
        ("GOOGLE_KEY", "google_api_key"),
        ("VERCEL_TOKEN", "vercel_token"),
        ("NEON_KEY", "neon_key"),
        ("JWT", "jwt"),
    ],
)
def test_vendor_keys(r, key, kind):
    out = r.redact(f"here: {SECRETS[key]} done")
    assert SECRETS[key] not in out
    assert f"[REDACTED:{kind}]" in out
    assert r.counts[kind] == 1


def test_openai_does_not_eat_anthropic(r):
    out = r.redact(SECRETS["ANTHROPIC_KEY"])
    assert out == "[REDACTED:anthropic_key]"
    assert r.counts["openai_key"] == 0


def test_aws_secret(r):
    out = r.redact(f"aws_secret_access_key = {SECRETS['AWS_SECRET']}")
    assert SECRETS["AWS_SECRET"] not in out
    assert "aws_secret_access_key = [REDACTED:aws_secret_key]" == out


def test_pem_block(r):
    out = r.redact(f"key:\n{PEM}\nafter")
    assert "BEGIN RSA" not in out and SECRETS["PEM_BODY_LINE"] not in out
    assert out == "key:\n[REDACTED:pem_block]\nafter"


def test_bearer(r):
    out = r.redact(f"Authorization: Bearer {SECRETS['BEARER']}")
    assert out == "Authorization: Bearer [REDACTED:bearer_token]"


def test_connection_string(r):
    s = f"postgresql://neondb_owner:{SECRETS['DB_PASSWORD']}@ep-cool-1.us-east-2.aws.neon.tech/neondb?sslmode=require"
    out = r.redact(s)
    assert SECRETS["DB_PASSWORD"] not in out and "neondb_owner" not in out
    assert out.startswith("postgresql://[REDACTED:conn_credentials]@ep-cool-1")


def test_env_lines(r):
    text = f"API_SECRET={SECRETS['ENV_SECRET']}\nexport DB_PASSWORD='hunter2'\nNODE_ENV=production\nPORT=3000\n"
    out = r.redact(text)
    assert SECRETS["ENV_SECRET"] not in out and "hunter2" not in out
    assert "API_SECRET=[REDACTED:env_value]" in out
    assert "export DB_PASSWORD='[REDACTED:env_value]'" in out
    assert "NODE_ENV=production" in out and "PORT=3000" in out


def test_card_luhn(r):
    out = r.redact(f"card {SECRETS['CARD']} and spaced 4111 1111 1111 1111")
    assert SECRETS["CARD"] not in out and "4111 1111 1111 1111" not in out
    assert r.counts["card_number"] == 2


def test_luhn_no_false_positive_on_order_numbers(r):
    # These pass Luhn but don't start with a card prefix, or fail Luhn outright.
    order_numbers = ["1000234567891232", "9000000000000008", "4111111111111112", "1234567890123"]
    assert luhn_ok("1000234567891232")
    text = " ".join(f"order #{n}" for n in order_numbers)
    assert r.redact(text) == text
    assert r.counts["card_number"] == 0


def test_email_allowlist(r):
    out = r.redact("mail me@ourteam.dev or ME@OURTEAM.DEV, not stranger@corp.io; git@github.com:o/r.git")
    assert "me@ourteam.dev" in out and "ME@OURTEAM.DEV" in out
    assert "stranger@corp.io" not in out and "[EMAIL]" in out
    assert "git@github.com" in out
    assert r.counts["email"] == 1


def test_package_scopes_are_not_emails(r):
    text = "npm i @types/node @vercel/og"
    assert r.redact(text) == text


def test_phone_allowlist(r):
    out = r.redact("call (310) 555-0123 or +1 (415) 555-0199 or 212-555-0147")
    assert "(310) 555-0123" in out
    assert "415" not in out and "212-555-0147" not in out
    assert r.counts["phone"] == 2


def test_phone_ignores_bare_ids_and_timestamps(r):
    text = "epoch 1732291234 pid 4155550199 build 20261122 v1.2.3"
    assert r.redact(text) == text


def test_entropy(r):
    out = r.redact(f"value {SECRETS['ENTROPY_BLOB']} end")
    assert SECRETS["ENTROPY_BLOB"] not in out and "[REDACTED:high_entropy]" in out


def test_entropy_allowlists_sha_and_uuid(r):
    sha = "3f9a1c2e4b5d6f7081928374655647382910abcd"
    u = "0b6f1d2c-3a4e-4f5a-8b6c-7d8e9f0a1b2c"
    text = f"commit {sha} request {u}"
    assert r.redact(text, tool_output=True) == text
    assert r.redact(text) == text


def test_entropy_leaves_identifiers_and_paths(r):
    text = "use_the_extremely_long_function_name_here /Users/test/Code/some-really-long-project-name/file.tsx"
    assert r.redact(text) == text
    assert shannon_entropy("aaaa") == 0


def test_redact_obj_nested(r):
    obj = {"a": [f"k {SECRETS['GITHUB_TOKEN']}"], "b": {"c": 3}}
    out = r.redact_obj(obj)
    assert SECRETS["GITHUB_TOKEN"] not in str(out) and out["b"]["c"] == 3


def test_idempotent(r):
    once = r.redact(f"{SECRETS['ANTHROPIC_KEY']} x@y.com")
    assert r.redact(once) == once


def test_inline_prose_secrets(r):
    out = r.redact("the password is hunter2x9! and token: ab12cd34ef")
    assert "hunter2x9" not in out and "ab12cd34ef" not in out
    assert r.counts["inline_secret"] == 2


def test_inline_leaves_ordinary_prose(r):
    text = "build the password reset flow and refresh the token cache; use pwd to print the dir"
    assert r.redact(text) == text


@pytest.mark.parametrize(
    "ident",
    [
        "session_01ExZU9qyhGUDPwV12DGwE4z",
        "toolu_01AbCdEfGh2345IjKlMnOpQrSt",
        "20261121T103000Z-a8f3c9-run-1-xy",
        "ep-shiny-bird-a8f3k2p9-pooler-us-east-2",
        "gpt5x-codex-automation-nightly-report-4",
        "ProjectDashboardOverviewWidget9",
        "thread9f8e7d6c5b4a-0b6f1d2c-3a4e-4f5a-8b6c-7d8e9f0a1b2c",
    ],
)
def test_identifiers_are_not_secrets(r, ident):
    assert r.redact(f"id {ident} ok") == f"id {ident} ok"


def test_random_token_with_dashes_still_caught(r):
    tok = "Zx9" + SECRETS["ENTROPY_BLOB"][:14] + "-" + SECRETS["ENTROPY_BLOB"][14:30]
    assert "[REDACTED:high_entropy]" in r.redact(f"value {tok}")


def test_hex_key_next_to_keyword(r):
    hexkey = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    for text in (f'"api_key": "{hexkey}"', f"X-Auth-Token: {hexkey}", f"secret={hexkey}"):
        assert hexkey not in r.redact(text), text


def test_plain_hashes_survive(r):
    text = "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08 ok; commit 3f9a1c2e4b5d"
    assert r.redact(text) == text


def test_base64_with_slashes(r):
    b64 = SECRETS["AWS_SECRET"]  # 40 chars from a base64 alphabet incl. '/' and '+'
    b64 = b64[:10] + "/" + b64[10:20] + "/" + b64[20:]
    out = r.redact(f"creds {b64} end")
    assert b64 not in out


def test_paths_with_slashes_survive(r):
    text = "edit src/app/dashboard/settings/page.tsx and DigitalBoutique-ai/loyalty-program/pull/12 and a/b/c"
    assert r.redact(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "token" + " " * 20000 + "x",
        "API_KEY=" + "a" * 4000 + " " * 2000,
        "X=" + " " * 20000,
        ("a1" * 2000 + "/") * 10,
        "key_" * 20000,
        ("password: " + " " * 500 + "secret= ") * 200,
    ],
)
def test_no_catastrophic_backtracking(r, text):
    import time

    t0 = time.perf_counter()
    r.redact(text)
    assert time.perf_counter() - t0 < 1.0


def test_unterminated_pem(r):
    cut = PEM.rsplit("\n", 2)[0]  # END line missing
    out = r.redact("key:\n" + cut)
    assert SECRETS["PEM_BODY_LINE"] not in out and out == "key:\n[REDACTED:pem_block]"


def test_cache_replays_counts(r):
    t = f"k {SECRETS['GITHUB_TOKEN']}"
    assert r.redact(t) == r.redact(t)
    assert r.counts["github_token"] == 2


def test_safe_cut_never_splits_tokens():
    from parsers import SAFE_MARGIN, safe_cut

    key = SECRETS["ANTHROPIC_KEY"]
    for offset in range(-60, 60, 7):
        s = "x " * ((1000 + SAFE_MARGIN + offset) // 2) + key + " tail " + "y " * 5000
        cut = safe_cut(s, 1000)
        assert key in cut or key[:8] not in cut
