"""Per-agent session parsers behind one interface.

Each parser turns one transcript file into a ``RawSession`` held in memory only. Raw text is
never written to disk from here; ingest.py redacts a RawSession before anything is saved.

Both Claude Code and Codex change their formats often, so unknown record types are counted
in ``RawSession.unknown_types`` and skipped. A malformed line is counted, never fatal.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

MAX_TEXT = 20_000  # per turn, after which text is truncated
MAX_RESULT = 2_000  # subagent summaries / error snippets
MAX_INPUT = 300


@dataclass
class Source:
    """One place sessions are read from: a Claude config dir, a CODEX_HOME, or an inbox dir."""

    agent: str  # claude | codex | claude_ai
    root: Path  # local path (after --pull, the local copy)
    machine: str
    account: str | None = None  # explicit mapping from config
    label: str = ""
    history_ids: set[str] = field(default_factory=set)  # Claude: sessionIds in this dir's history
    since: datetime | None = None  # a pulled machine catching up after missed pulls reads from its own last good pull


@dataclass
class ToolCall:
    name: str
    input_summary: str = ""
    call_id: str | None = None
    exit_code: int | None = None
    error: str | None = None
    rejected_by_user: bool = False
    permission: str | None = None
    result_summary: str | None = None  # kept only for subagent (Task/Agent) results
    edits: list[tuple[str, str | None, str]] = field(default_factory=list)  # (path, old, new), raw: hashed after redaction


@dataclass
class Turn:
    role: str  # user | assistant
    ts: str | None
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    msg_id: str | None = None


@dataclass
class RawSession:
    session_id: str
    agent: str
    machine: str
    source_path: str
    cwd: str | None = None
    git_branch: str | None = None
    turns: list[Turn] = field(default_factory=list)
    timestamps: list[datetime] = field(default_factory=list)
    tokens: dict = field(default_factory=dict)
    account_hints: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    unknown_types: Counter = field(default_factory=Counter)
    usage_events: list = field(default_factory=list)  # (ts, tokens_in, tokens_out) increments
    malformed_lines: int = 0
    is_subagent: bool = False

    @property
    def started_at(self) -> datetime | None:
        return min(self.timestamps) if self.timestamps else None

    @property
    def ended_at(self) -> datetime | None:
        return max(self.timestamps) if self.timestamps else None


def parse_ts(s) -> datetime | None:
    if s is None:
        return None
    try:
        if isinstance(s, int | float):
            return datetime.fromtimestamp(s / 1000 if s > 1e11 else s, UTC)
        s = str(s).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _iter_json_lines(fh: Iterable[str], sess: RawSession) -> Iterator[dict]:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            sess.malformed_lines += 1
            continue
        if isinstance(obj, dict):
            yield obj
        else:
            sess.malformed_lines += 1


SAFE_MARGIN = 1024  # keep at least this much past the display limit
SAFE_SCAN = 65_536  # how far to look for whitespace before giving up


def safe_cut(s: str | None, limit: int) -> str:
    """Bound memory without ever splitting a token.

    Truncating to `limit` before redaction could cut a key into a fragment the patterns no longer
    recognise. So parsers keep at least `limit + SAFE_MARGIN` chars and extend the cut to the next
    whitespace; redaction runs on that, and ingest truncates to `limit` only afterwards. A single
    token longer than SAFE_SCAN is kept to SAFE_SCAN chars, which is still long enough for every
    pattern (and the entropy check) to see it.
    """
    s = s or ""
    start = limit + SAFE_MARGIN
    if len(s) <= start:
        return s
    m = re.search(r"\s", s[start : start + SAFE_SCAN])
    return s[: start + m.start()] if m else s[: start + SAFE_SCAN]


_raw = safe_cut


def truncate(s: str | None, n: int) -> str:
    """Only ever called on text that has already been redacted (see ingest.normalize)."""
    if not s:
        return ""
    return s if len(s) <= n else s[:n] + f"… [truncated {len(s) - n} chars]"


def _summarize_input(name: str, inp) -> str:
    if isinstance(inp, str):
        return _raw(inp, MAX_INPUT)
    if not isinstance(inp, dict):
        return _raw(json.dumps(inp, default=str), MAX_INPUT)
    for key in ("command", "cmd", "file_path", "path", "pattern", "url", "query", "skill", "description"):
        if key in inp and inp[key]:
            v = inp[key]
            v = " ".join(v) if isinstance(v, list) else str(v)
            extra = ""
            if key == "description" and inp.get("subagent_type"):
                extra = f" [{inp['subagent_type']}]"
            return _raw(f"{key}={v}{extra}", MAX_INPUT)
    return _raw(json.dumps(inp, default=str, sort_keys=True), MAX_INPUT)


MAX_EDIT = 50_000
_PATCH_FILE_RE = re.compile(r"^\*\*\* (Update|Add|Delete) File: (.+)$")


def _patch_edits(patch: str) -> list[tuple[str, str | None, str]]:
    """Codex apply_patch → one (path, removed lines, added lines) per hunk."""
    out: list[tuple[str, str | None, str]] = []
    path, kind, old, new = None, None, [], []

    def flush():
        if path and (old or new):
            out.append((path, "\n".join(old) if kind != "Add" else None, "\n".join(new)))

    for line in patch.splitlines():
        m = _PATCH_FILE_RE.match(line)
        if m or line.startswith("@@") or line.startswith("*** End Patch"):
            flush()
            old, new = [], []
            if m:
                kind, path = m.group(1), m.group(2).strip()
            continue
        if line.startswith("-"):
            old.append(line[1:])
        elif line.startswith("+"):
            new.append(line[1:])
    flush()
    return out


def _edits_of(name: str, inp) -> list[tuple[str, str | None, str]]:
    """File edits a tool call makes, so detect can spot an edit that's later reverted."""
    cut = lambda v: safe_cut(v, MAX_EDIT) if isinstance(v, str) else None  # noqa: E731
    if isinstance(inp, str):
        return _patch_edits(inp) if "*** Begin Patch" in inp else []
    if not isinstance(inp, dict):
        return []
    fp = inp.get("file_path") or inp.get("path")
    if name == "Edit" and fp and isinstance(inp.get("new_string"), str):
        return [(fp, cut(inp.get("old_string")), cut(inp["new_string"]))]
    if name == "MultiEdit" and fp and isinstance(inp.get("edits"), list):
        return [(fp, cut(e.get("old_string")), cut(e.get("new_string")) or "") for e in inp["edits"] if isinstance(e, dict)]
    if name == "Write" and fp and isinstance(inp.get("content"), str):
        return [(fp, None, cut(inp["content"]))]
    for v in (inp.get("input"), inp.get("patch"), inp.get("command"), inp.get("cmd")):
        v = " ".join(v) if isinstance(v, list) else v
        if isinstance(v, str) and "*** Begin Patch" in v:
            return _patch_edits(v)
    return []


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                if b.get("type") in ("text", "input_text", "output_text") and b.get("text"):
                    parts.append(b["text"])
                elif b.get("type") == "tool_result":
                    parts.append(_block_text(b.get("content")))
            elif isinstance(b, str):
                parts.append(b)
    return "\n".join(p for p in parts if p)


_SYSREM_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>")
_EXIT_RE = re.compile(r"(?:Exit code[: ]+|exited with code |\"exit_code\":\s*)(-?\d+)", re.I)
_REJECT_MARKERS = (
    "the user doesn't want to proceed with this tool use",
    "user rejected",
    "rejected by user",
    "user denied",
    "aborted by user",
    "the user declined",
)


def _exit_code(text: str) -> int | None:
    m = _EXIT_RE.search(text or "")
    return int(m.group(1)) if m else None


def _is_rejection(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _REJECT_MARKERS)


# --------------------------------------------------------------------------------------------
# Claude Code
# --------------------------------------------------------------------------------------------


class ClaudeCodeParser:
    agent = "claude"
    KNOWN_IGNORED = {
        "attachment", "file-history-snapshot", "summary", "system", "api-request-blob", "data-flow-records",
        "api-request", "last-prompt", "mode", "permission-mode", "session-owner", "atis-latch",
        "bridge-session", "ai-title", "tools-used", "api-request-shape", "queue-operation",
        "custom-title", "tag", "agent-name", "pr-link", "worktree-state", "content-replacement",
        "file-history-delta", "cost-state", "frame-link", "history-suppression", "artifact-autoreact-ledger",
        "derived-from",
    }  # fmt: skip
    SUBAGENT_TOOLS = {"Task", "Agent"}

    @staticmethod
    def is_subagent_path(p: Path) -> bool:
        return p.name.startswith("agent-") or "subagents" in p.parts

    def discover(self, src: Source, since: datetime) -> list[Path]:
        proj = src.root / "projects"
        if not proj.exists():
            return []
        out = []
        cutoff = since.timestamp()
        for p in proj.glob("*/*.jsonl"):
            if self.is_subagent_path(p):
                continue
            try:
                if p.stat().st_mtime >= cutoff:
                    out.append(p)
            except OSError:
                continue
        return sorted(out)

    def parse(self, path: Path, src: Source) -> RawSession | None:
        if self.is_subagent_path(path):
            return None
        sess = RawSession(session_id=path.stem, agent=self.agent, machine=src.machine, source_path=str(path))
        pending: dict[str, ToolCall] = {}
        usage_by_msg: dict[str, dict] = {}
        with open(path, encoding="utf-8", errors="replace") as fh:
            for r in _iter_json_lines(fh, sess):
                self._record(r, sess, pending, usage_by_msg)
        tok = Counter()
        for ts, u in usage_by_msg.values():
            t_in = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if ts:
                sess.usage_events.append((ts, t_in, int(u.get("output_tokens") or 0)))
            tok["input"] += int(u.get("input_tokens") or 0)
            tok["cache_creation"] += int(u.get("cache_creation_input_tokens") or 0)
            tok["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
            tok["output"] += int(u.get("output_tokens") or 0)
        sess.tokens = dict(tok)
        if not sess.turns and not sess.timestamps:
            return None
        return sess

    def _record(self, r: dict, sess: RawSession, pending: dict, usage_by_msg: dict) -> None:
        t = r.get("type")
        if r.get("isSidechain"):
            return
        ts = parse_ts(r.get("timestamp"))
        for k in ("accountUuid", "ownerAccountUuid"):
            if r.get(k):
                sess.account_hints.setdefault("claude_account_uuids", set()).add(r[k])
        if r.get("sessionId") and r["sessionId"] != sess.session_id and "orig_session_id" not in sess.meta:
            sess.meta["orig_session_id"] = r["sessionId"]
        if t in self.KNOWN_IGNORED:
            return
        if t not in ("user", "assistant"):
            sess.unknown_types[f"claude:{t}"] += 1
            return
        if ts:
            sess.timestamps.append(ts)
        sess.cwd = r.get("cwd") or sess.cwd
        sess.git_branch = r.get("gitBranch") or sess.git_branch
        if r.get("version"):
            sess.meta["cli_version"] = r["version"]
        if r.get("entrypoint"):
            sess.meta["entrypoint"] = r["entrypoint"]
        msg = r.get("message") or {}
        content = msg.get("content")
        iso = ts.isoformat() if ts else None

        if t == "assistant":
            mid = msg.get("id")
            if mid and msg.get("usage"):
                usage_by_msg[mid] = (ts, msg["usage"])
            last = sess.turns[-1] if sess.turns else None
            if last and last.role == "assistant" and mid and last.msg_id == mid:
                turn = last
            else:
                turn = Turn(role="assistant", ts=iso, msg_id=mid)
                sess.turns.append(turn)
            for b in content if isinstance(content, list) else [content]:
                if isinstance(b, str):
                    turn.text = _raw((turn.text + "\n" + b).strip(), MAX_TEXT)
                elif isinstance(b, dict):
                    if b.get("type") == "text":
                        turn.text = _raw((turn.text + "\n" + (b.get("text") or "")).strip(), MAX_TEXT)
                    elif b.get("type") == "tool_use":
                        name = b.get("name") or "?"
                        tc = ToolCall(name=name, input_summary=_summarize_input(name, b.get("input")),
                                      call_id=b.get("id"), edits=_edits_of(name, b.get("input")))  # fmt: skip
                        turn.tool_calls.append(tc)
                        if tc.call_id:
                            pending[tc.call_id] = tc
            return

        # user record: either real user text, or tool results
        if r.get("isMeta"):
            return
        texts = []
        blocks = content if isinstance(content, list) else [content]
        pd = r.get("permissionDecision") if isinstance(r.get("permissionDecision"), dict) else None
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                tc = pending.pop(b.get("tool_use_id"), None)
                rtext = _block_text(b.get("content"))
                if tc is None:
                    continue
                if pd:
                    tc.permission = f"{pd.get('decision')}:{pd.get('source')}"
                    if (
                        str(pd.get("decision")).lower() in ("deny", "reject", "rejected")
                        and "user" in str(pd.get("source", "")).lower()
                    ):
                        tc.rejected_by_user = True
                if _is_rejection(rtext):
                    tc.rejected_by_user = True
                if b.get("is_error"):
                    tc.error = _raw(rtext, MAX_RESULT // 4) or "error"
                    tc.exit_code = _exit_code(rtext)
                elif tc.name == "Bash":
                    tc.exit_code = _exit_code(rtext[:200]) or 0
                if tc.name in self.SUBAGENT_TOOLS:
                    tc.result_summary = _raw(rtext, MAX_RESULT)
            elif isinstance(b, dict) and b.get("type") == "text":
                texts.append(b.get("text") or "")
            elif isinstance(b, str):
                texts.append(b)
        text = _SYSREM_RE.sub("", "\n".join(texts)).strip()
        if text:
            sess.turns.append(Turn(role="user", ts=iso, text=_raw(text, MAX_TEXT)))


# --------------------------------------------------------------------------------------------
# Codex
# --------------------------------------------------------------------------------------------


class CodexParser:
    agent = "codex"
    INJECTED_PREFIXES = (
        "<environment_context>", "# agents.md instructions", "<user_instructions>",
        "<permissions instructions>", "<turn_aborted>", "<user_shell_command>",
    )  # fmt: skip
    KNOWN_IGNORED = {"world_state", "compacted", "token_usage_record", "turn_context", "event_msg",
                     "inter_agent_communication_metadata"}  # fmt: skip
    SUBAGENT_SOURCES = {"agent_created_thread", "subagent"}

    def discover(self, src: Source, since: datetime) -> list[Path]:
        out = []
        cutoff = since.timestamp()
        for sub, pats in (("sessions", ("*/*/*/rollout-*.jsonl", "*/*/*/rollout-*.jsonl.zst")),
                          ("archived_sessions", ("rollout-*.jsonl", "rollout-*.jsonl.zst"))):  # fmt: skip
            d = src.root / sub
            if not d.exists():
                continue
            for pat in pats:
                for p in d.glob(pat):
                    try:
                        if p.stat().st_mtime >= cutoff:
                            out.append(p)
                    except OSError:
                        continue
        return sorted(out)

    @staticmethod
    def _open(path: Path) -> io.TextIOBase:
        if path.suffix == ".zst":
            zstd = shutil.which("zstd")
            if not zstd:
                raise RuntimeError("zstd not installed; cannot read archived Codex sessions")
            data = subprocess.run([zstd, "-dcq", str(path)], capture_output=True, check=True).stdout
            return io.StringIO(data.decode("utf-8", errors="replace"))
        return open(path, encoding="utf-8", errors="replace")

    def parse(self, path: Path, src: Source) -> RawSession | None:
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", path.name)
        sid = m.group(1) if m else path.name.split(".")[0]
        sess = RawSession(session_id=sid, agent=self.agent, machine=src.machine, source_path=str(path))
        calls: dict[str, ToolCall] = {}
        tok_total = None
        tok_sum = Counter()
        with self._open(path) as fh:
            for r in _iter_json_lines(fh, sess):
                rtype = r.get("type")
                payload = r.get("payload") if isinstance(r.get("payload"), dict) else None
                ts = parse_ts(r.get("timestamp"))
                # Legacy (2025) format: no envelope. First line is meta, then bare items.
                if payload is None:
                    if "instructions" in r and "id" in r and rtype is None:
                        rtype, payload = "session_meta", r
                    elif rtype in ("message", "function_call", "function_call_output", "reasoning",
                                   "custom_tool_call", "custom_tool_call_output", "local_shell_call"):  # fmt: skip
                        payload, rtype = r, "response_item"
                    elif rtype is None and r.get("record_type") == "state":
                        continue
                    else:
                        sess.unknown_types[f"codex:{rtype}"] += 1
                        continue
                if rtype == "session_meta":
                    sess.session_id = payload.get("id") or sess.session_id
                    sess.cwd = payload.get("cwd") or sess.cwd
                    g = payload.get("git") or {}
                    sess.git_branch = g.get("branch") or sess.git_branch
                    if payload.get("creator_account_id"):
                        sess.account_hints["codex_account_ids"] = {payload["creator_account_id"]}
                    sess.meta["cli_version"] = payload.get("cli_version")
                    sess.meta["originator"] = payload.get("originator")
                    sess.meta["thread_source"] = payload.get("thread_source")
                    if payload.get("thread_source") in self.SUBAGENT_SOURCES or (
                        isinstance(payload.get("source"), dict) and "subagent" in payload["source"]
                    ):
                        sess.is_subagent = True
                    if ts:
                        sess.timestamps.append(ts)
                    continue
                if rtype == "turn_context":
                    sess.cwd = payload.get("cwd") or sess.cwd
                    if payload.get("model"):
                        sess.meta["model"] = payload["model"]
                    continue
                if rtype == "event_msg":
                    if payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                        new = payload["info"].get("total_token_usage")
                        if new:
                            prev = tok_total or {}
                            d_in = int(new.get("input_tokens", 0)) - int(prev.get("input_tokens", 0))
                            d_out = int(new.get("output_tokens", 0)) - int(prev.get("output_tokens", 0))
                            if ts and (d_in > 0 or d_out > 0):
                                sess.usage_events.append((ts, max(d_in, 0), max(d_out, 0)))
                            tok_total = new
                    continue
                if rtype == "token_usage_record":
                    u = payload.get("usage") or {}
                    for k, v in u.items():
                        if isinstance(v, int):
                            tok_sum[k] += v
                    continue
                if rtype in self.KNOWN_IGNORED:
                    continue
                if rtype != "response_item":
                    sess.unknown_types[f"codex:{rtype}"] += 1
                    continue
                if ts:
                    sess.timestamps.append(ts)
                self._item(payload, sess, calls, ts.isoformat() if ts else None)
        u = tok_total or tok_sum
        if u:
            sess.tokens = {
                "input": int(u.get("input_tokens", 0)) - int(u.get("cached_input_tokens", 0)),
                "cache_read": int(u.get("cached_input_tokens", 0)),
                "cache_creation": int(u.get("cache_write_input_tokens", 0)),
                "output": int(u.get("output_tokens", 0)),
            }
        if not sess.turns and not sess.timestamps:
            return None
        return sess

    def _item(self, p: dict, sess: RawSession, calls: dict, iso: str | None) -> None:
        it = p.get("type")
        if it == "message":
            role = p.get("role")
            if role not in ("user", "assistant"):
                return
            text = _block_text(p.get("content"))
            if role == "user":
                stripped = text.lstrip().lower()
                if any(stripped.startswith(x) for x in self.INJECTED_PREFIXES):
                    return
            if not text.strip():
                return
            last = sess.turns[-1] if sess.turns else None
            if role == "assistant" and last and last.role == "assistant" and not last.text:
                last.text = _raw(text, MAX_TEXT)
            else:
                sess.turns.append(Turn(role=role, ts=iso, text=_raw(text, MAX_TEXT)))
            return
        if it in ("function_call", "custom_tool_call", "local_shell_call"):
            name = p.get("name") or ("shell" if it == "local_shell_call" else "?")
            raw = p.get("arguments") if it == "function_call" else p.get("input")
            if it == "local_shell_call":
                raw = (p.get("action") or {}).get("command")
            inp = raw
            if isinstance(raw, str):
                try:
                    inp = json.loads(raw)
                except json.JSONDecodeError:
                    inp = raw
            tc = ToolCall(name=name, input_summary=_summarize_input(name, inp), call_id=p.get("call_id"),
                          edits=_edits_of(name, inp))  # fmt: skip
            last = sess.turns[-1] if sess.turns else None
            if not last or last.role != "assistant":
                last = Turn(role="assistant", ts=iso)
                sess.turns.append(last)
            last.tool_calls.append(tc)
            if tc.call_id:
                calls[tc.call_id] = tc
            if tc.name in ("spawn_agent",):
                tc.result_summary = ""
            return
        if it in ("function_call_output", "custom_tool_call_output"):
            tc = calls.pop(p.get("call_id"), None)
            if tc is None:
                return
            out = p.get("output")
            if isinstance(out, dict):
                out = out.get("content") or json.dumps(out)
            text = _block_text(out) if not isinstance(out, str) else out
            code = _exit_code(text)
            tc.exit_code = code
            if code not in (None, 0):
                tc.error = _raw(text, MAX_RESULT // 4)
            if _is_rejection(text):
                tc.rejected_by_user = True
            if tc.name in ("spawn_agent", "wait"):
                tc.result_summary = _raw(text, MAX_RESULT)
            return
        if it in ("reasoning", "additional_tools", "web_search_call", "agent_message"):  # agent_message: agent-to-agent
            return
        sess.unknown_types[f"codex_item:{it}"] += 1


# --------------------------------------------------------------------------------------------
# claude.ai export
# --------------------------------------------------------------------------------------------


class ClaudeAIParser:
    """Reads conversations.json or a claude.ai export ZIP from inbox/<account>/."""

    agent = "claude_ai"

    def discover(self, src: Source, since: datetime) -> list[Path]:
        if not src.root.exists():
            return []
        return sorted([p for p in src.root.rglob("*") if p.name == "conversations.json" or p.suffix.lower() == ".zip"])

    def iter_conversations(self, path: Path) -> Iterator[dict]:
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for n in z.namelist():
                    if n.endswith("conversations.json"):
                        yield from json.loads(z.read(n).decode("utf-8", errors="replace"))
        else:
            yield from json.loads(path.read_text(encoding="utf-8", errors="replace"))

    def parse_all(self, path: Path, src: Source, since: datetime) -> Iterator[RawSession]:
        for conv in self.iter_conversations(path):
            if not isinstance(conv, dict) or not conv.get("uuid"):
                continue
            sess = RawSession(session_id=conv["uuid"], agent=self.agent, machine=src.machine,
                              source_path=f"{path}#{conv['uuid']}")  # fmt: skip
            sess.meta["title"] = conv.get("name")
            for m in conv.get("chat_messages") or []:
                ts = parse_ts(m.get("created_at"))
                if ts:
                    sess.timestamps.append(ts)
                role = {"human": "user", "assistant": "assistant"}.get(m.get("sender"))
                if not role:
                    sess.unknown_types[f"claude_ai:{m.get('sender')}"] += 1
                    continue
                text = m.get("text") or _block_text(m.get("content"))
                sess.turns.append(Turn(role=role, ts=ts.isoformat() if ts else None, text=_raw(text, MAX_TEXT)))
            for k in ("created_at", "updated_at"):
                t = parse_ts(conv.get(k))
                if t:
                    sess.timestamps.append(t)
            if sess.ended_at and sess.ended_at >= since:
                yield sess


# --------------------------------------------------------------------------------------------
# Windows (out of scope for v1)
# --------------------------------------------------------------------------------------------


class WindowsAdapter:
    """Stub. Windows and Lenovo machines are out of scope for v1.

    A future version would pull %USERPROFILE%\\.claude\\projects and %USERPROFILE%\\.codex over
    SSH (OpenSSH server on Windows) and reuse ClaudeCodeParser / CodexParser unchanged.
    """

    def pull(self, machine: dict, *args, **kwargs) -> list[Path]:
        raise NotImplementedError("Windows machines are out of scope for evolve v1")


PARSERS = {"claude": ClaudeCodeParser(), "codex": CodexParser(), "claude_ai": ClaudeAIParser()}
