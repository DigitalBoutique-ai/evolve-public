from pathlib import Path

from accounts import UNKNOWN, AccountResolver
from parsers import RawSession, Source

CFG = {
    "machines": {"m1": {"home": "/Users/t"}},
    "accounts": {"ana": {"claude_account_uuids": ["U-ANA"]}, "sam": {"claude_account_uuids": ["U-SAM"]}},
    "project_globs": [{"machine": "m1", "path": "~/Code/acme-*", "account": "acme"}],
}


def sess(sid="s1", uuids=(), cwd=None):
    s = RawSession(session_id=sid, agent="claude", machine="m1", source_path="x", cwd=cwd)
    if uuids:
        s.account_hints["claude_account_uuids"] = set(uuids)
    return s


def src(account=None, history=()):
    return Source(agent="claude", root=Path("/x"), machine="m1", account=account, history_ids=set(history))


def test_account_id_beats_config_dir():
    r = AccountResolver(CFG)
    assert r.resolve(sess(uuids=["U-SAM"]), src("ana")) == ("sam", "account_id")
    assert r.conflicts == 1


def test_config_dir_when_no_id():
    r = AccountResolver(CFG)
    assert r.resolve(sess(), src("ana")) == ("ana", "config_dir")


def test_session_with_two_account_ids_is_not_guessed():
    r = AccountResolver(CFG)
    assert r.resolve(sess(uuids=["U-ANA", "U-SAM"]), src()) == (UNKNOWN, "unresolved")


def test_shared_folder_uses_history_attribution():
    a, b = src("ana", history=["s1"]), src("sam", history=["s2"])
    r = AccountResolver(CFG, {"g": [a, b]})
    assert r.resolve(sess("s1"), a, "g") == ("ana", "config_dir")
    assert r.resolve(sess("s2"), a, "g") == ("sam", "config_dir")
    # in neither history, or in both: the folder can't decide
    assert r.resolve(sess("s3"), a, "g")[0] == UNKNOWN
    both = AccountResolver(CFG, {"g": [src("ana", ["s4"]), src("sam", ["s4"])]})
    assert both.resolve(sess("s4"), a, "g")[0] == UNKNOWN


def test_shared_folder_same_account_is_fine():
    a, b = src("ana"), src("ana")
    assert AccountResolver(CFG, {"g": [a, b]}).resolve(sess(), a, "g") == ("ana", "config_dir")


def test_glob_fallback_and_unknown():
    r = AccountResolver(CFG)
    assert r.resolve(sess(cwd="/Users/t/Code/acme-site/web"), src()) == ("acme", "project_glob")
    assert r.resolve(sess(cwd="/Users/t/Code/acme-site"), src()) == ("acme", "project_glob")
    assert r.resolve(sess(cwd="/Users/t/Code/other"), src()) == (UNKNOWN, "unresolved")
