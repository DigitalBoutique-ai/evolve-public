"""Account resolution. Accounts are walls: every record gets exactly one account label.

Order of precedence:
  1. Explicit mapping.
     a. The account ID the agent wrote into the transcript (Claude ``accountUuid``, Codex
        ``creator_account_id``) mapped to an account in config. This is the most reliable signal,
        because several Claude config dirs can share one symlinked ``projects/`` folder.
     b. The config dir / CODEX_HOME the session was read from. When several config dirs share
        one ``projects/`` folder, the dir is only trusted if exactly one of those dirs lists the
        session in its ``history.jsonl``.
  2. Machine + project-path glob from config.
  3. ``unknown``: counted, never mined for quotes.
"""

from __future__ import annotations

import fnmatch
import os

from evolve_config import expand
from parsers import RawSession, Source

UNKNOWN = "unknown"


class AccountResolver:
    def __init__(self, cfg: dict, groups: dict[str, list[Source]] | None = None):
        self.cfg = cfg
        self.uuid_map: dict[str, str] = {}
        self.codex_map: dict[str, str] = {}
        for name, a in (cfg.get("accounts") or {}).items():
            for u in (a or {}).get("claude_account_uuids", []) or []:
                self.uuid_map[str(u)] = name
            for u in (a or {}).get("codex_account_ids", []) or []:
                self.codex_map[str(u)] = name
        # groups: realpath of a shared session folder -> all sources reading it
        self.groups = groups or {}
        self.conflicts = 0

    def _by_hint(self, sess: RawSession) -> str | None:
        found = set()
        for u in sess.account_hints.get("claude_account_uuids", ()):
            if u in self.uuid_map:
                found.add(self.uuid_map[u])
        for u in sess.account_hints.get("codex_account_ids", ()):
            if u in self.codex_map:
                found.add(self.codex_map[u])
        if len(found) == 1:
            return found.pop()
        return None  # none, or a session that switched accounts: don't guess

    def _by_source(self, sess: RawSession, src: Source, group_key: str | None) -> str | None:
        members = self.groups.get(group_key, [src]) if group_key else [src]
        accounts = {m.account for m in members if m.account}
        if len(members) <= 1 or len(accounts) <= 1:
            return src.account if len(members) <= 1 else (accounts.pop() if accounts else None)
        # Shared folder with different accounts: only trust history.jsonl attribution.
        sid = sess.meta.get("orig_session_id") or sess.session_id
        claimed = {m.account for m in members if m.account and sid in m.history_ids}
        if len(claimed) == 1:
            return claimed.pop()
        return None

    def _by_glob(self, sess: RawSession) -> str | None:
        cwd = sess.cwd or ""
        machines = self.cfg.get("machines") or {}
        home = (machines.get(sess.machine) or {}).get("home")
        for rule in self.cfg.get("project_globs") or []:
            if not fnmatch.fnmatch(sess.machine, rule.get("machine", "*")):
                continue
            pat = expand(rule.get("path", ""), home) or ""
            if fnmatch.fnmatch(cwd, pat) or fnmatch.fnmatch(cwd, pat.rstrip("/") + "/*"):
                return rule.get("account")
        return None

    def resolve(self, sess: RawSession, src: Source, group_key: str | None = None) -> tuple[str, str]:
        by_hint = self._by_hint(sess)
        by_src = self._by_source(sess, src, group_key)
        if by_hint:
            if by_src and by_src != by_hint:
                self.conflicts += 1
            return by_hint, "account_id"
        if by_src:
            return by_src, "config_dir"
        by_glob = self._by_glob(sess)
        if by_glob:
            return by_glob, "project_glob"
        return UNKNOWN, "unresolved"


def realpath_key(p: str | os.PathLike) -> str:
    return os.path.realpath(os.fspath(p))
