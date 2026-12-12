"""Async push-dispatch session driver (#297 Stage 2 / 3, §3 / §3a).

Drives one client session over an event-driven transport (asyncssh process /
telnetlib3 stream) using the wire-assembly helpers (``_render_intro`` /
``_render_response``), so the byte stream is identical across the SSH and Telnet
transports — pinned by the byte-parity goldens in
``tests/plugins/test_ssh_byte_parity.py`` /
``tests/plugins/test_telnet_byte_parity.py``.

The spike (#296) proved that bridging a *blocking* shell loop per session is the
100-host failure source, so here the read loop is event-driven on the event-loop
thread and **only the blocking ``shell.dispatch``** is off-loaded to the bounded
executor (§2a). There is no per-session thread.

Two collaborators are injected so the driver stays transport- and
executor-agnostic (and unit-testable with fakes):

- ``transport``: an :class:`AsyncPushTransport` wrapping the real async I/O.
- ``dispatch``: an async callable that runs ``shell.dispatch(line)`` on the
  bounded executor and returns the :class:`DispatchResult`.
"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
import contextlib
import logging
from typing import TYPE_CHECKING, Literal, Protocol

from simnos.plugins.servers.tap_bridge import _assemble_wire, _render_intro, _render_response

if TYPE_CHECKING:
    from simnos.plugins.servers.tap_bridge import PushShell
    from simnos.plugins.shell.cmd_shell import DispatchResult, PendingChallenge

log = logging.getLogger(__name__)

# asyncssh stdin reads arrive in chunks; one read may carry several bytes/lines.
# The §3a byte state machine iterates the chunk byte-by-byte so per-character echo
# stays byte-stable regardless of how the transport segments the stream.
_READ_CHUNK = 4096


class AsyncPushTransport(Protocol):
    """Minimal async transport surface the session driver needs (§3a, claude#3).

    The ``recv`` is event-driven (an async read, not a blocking pull). ``send``
    buffers a write; ``drain`` applies flow-control backpressure at response
    boundaries so a slow client cannot make the server buffer without bound under
    the 100-host load.
    """

    #: Exceptions that mean "I/O failed / peer gone" for this transport.
    io_errors: tuple[type[BaseException], ...]

    #: The subset of ``io_errors`` raised by a write once the connection is closed —
    #: normally by the client, or by the server's own stop (#379). Logged at debug;
    #: any other write failure is logged as an error.
    disconnect_errors: tuple[type[BaseException], ...]

    #: RFC 854 CR NUL quirk switch (False for SSH, True for Telnet): True makes a
    #: NUL clear the pending CR-LF skip (CR NUL is a complete Telnet sequence).
    nul_resets_skip_lf: bool

    #: Short name for log messages ("ssh").
    name: str

    async def recv(self, n: int) -> bytes:
        """Read up to *n* bytes. Returns ``b""`` on EOF (peer closed)."""
        ...

    def send(self, data: bytes) -> None:
        """Queue *data* for the client (flushed by the transport / ``drain``)."""
        ...

    async def drain(self) -> None:
        """Wait until queued writes have drained below the transport's limit."""
        ...

    def page_rows(self) -> int | None:
        """Page height for the `--More--` pager, or None to disable paging (#307).

        ``None`` means the gate is off (no pty on SSH / NAWS not negotiated on
        Telnet) and the driver never pages. A positive int is the client's
        reported row count; a 0/negative pty height is left for the driver's
        ``_resolve_rows`` to fall back to the configured default.
        """
        ...


# --------------------------------------------------------------------- terminator
def _consume_terminator(byte: bytes, skip_lf: bool, nul_resets: bool) -> tuple[Literal["drop", "line", "char"], bool]:
    """Classify one input byte against the CR/LF/NUL terminator machine (#350).

    The single step function behind every byte consumer in this module (main
    loop / ``--More--`` pager / challenge answer / in-band login), so the four
    stay structurally byte-identical. Semantics are the main loop's — the
    reference implementation pinned by the byte-parity goldens:

    - NUL is dropped no matter the state (never echoed, never buffered);
      ``nul_resets`` (Telnet RFC 854: CR NUL is a complete sequence) also
      clears a pending ``skip_lf``, while SSH preserves it.
    - A pending ``skip_lf`` consumes an immediately following LF (the LF half
      of CR LF); any other byte clears the pending state and is classified
      normally.
    - CR / LF terminate the line; CR arms ``skip_lf`` for the next byte.

    Returns ``(event, next_skip_lf)`` with event one of ``"drop"`` (swallow the
    byte), ``"line"`` (line terminator), ``"char"`` (data byte — the caller
    decides echo / buffer / key handling). ``"char"`` always returns
    ``next_skip_lf=False`` because a pending ``skip_lf`` is only valid for the
    single byte after a CR.
    """
    if byte == b"\x00":
        return "drop", (False if nul_resets else skip_lf)
    if skip_lf and byte == b"\n":
        return "drop", False
    if byte in (b"\r", b"\n"):
        return "line", byte == b"\r"
    return "char", False


# --------------------------------------------------------------------- line editor
# Interactive line editing for the SSH push session (#303 P3-1). This rides ON TOP
# of the binary byte machine in run_async_push_session and only fires on keystrokes
# a scraper never sends — cursor moves, history, backspace, Tab. Regular characters
# (appended at the line end) and the CR/LF/NUL terminators are echoed/handled exactly
# as before, so the byte-parity goldens (which send only whole lines) are unchanged.
# Editing is gated by the `editing` flag (SSH=True, Telnet=False).
#
# Two simplifications, both interactive-only (a scraper never edits, so the wire
# contract is unaffected either way):
#   - Terminal-width wrapping is NOT modelled — the redraw assumes the line fits on
#     one row, so a line longer than the terminal miscounts its \b-based redraw
#     (horizontal-scroll/wrap is intentionally out of scope).
#   - The cursor moves by BYTE, not grapheme — ASCII-exact, multibyte best-effort
#     (editing a multibyte character may split it). Network CLIs are ASCII.

#: CSI/SS3 final sequence (after the ``\x1b[`` / ``\x1bO`` prefix) → editor action.
#: The values share a str namespace with `_consume_escape`'s control verdicts and
#: `_parse_escape`'s intermediate results, so `"pass"` / `"consumed"` /
#: `"incomplete"` / `"discard"` are RESERVED and must never be used as an action
#: name here (a disjoint assert in test_async_session.py pins this).
_CSI_ACTIONS = {
    b"A": "up",
    b"B": "down",
    b"C": "right",
    b"D": "left",
    b"H": "home",
    b"F": "end",
    b"1~": "home",
    b"4~": "end",
    b"3~": "delete",
}
_MAX_ESC_LEN = 8  # give up on an unterminated escape past this many bytes
_HISTORY_MAX = 1000  # per-session command-history cap (bounds long-session memory)
# Per-line input cap (#347): a client that never sends CR/LF must not grow the
# line buffer without bound. Real devices cap the edit buffer too (IOS ~256
# chars); 4096 is far above any realistic CLI line — the longest byte-parity
# golden line is 34 bytes — so the cap is unreachable for scrapers and the wire
# stays byte-identical. Past the cap a byte is dropped unechoed (the editor's
# "ignored, no bell" convention). Enforced at the client-byte growth points —
# `_LineEditor.insert` for the edited line, `_accept_capped_byte` for both
# credential readers (challenge answer #347 / pre-auth login #269) — and at
# `set_line` (the Tab-completion inflow that bypasses `insert` — an oversized
# replacement is refused); history / `_saved` re-entry is built from
# already-capped lines, so every inflow honours the bound.
_LINE_MAX = 4096
# Total wall-clock budget for one in-band login (#269): both prompts and both
# line reads. A client that never sends CR/LF must not hold an unauthenticated
# session open forever. Real devices bound the login response the same way, so
# the budget is natural for fidelity too, and interactive tests complete in
# milliseconds — orders of magnitude below it. Running out is folded into
# "authentication failed" rather than raised, so it joins the existing
# close-on-failure path at both call sites; a `TimeoutError` the transport itself
# raised still propagates (see `async_interactive_login`).
_LOGIN_DEADLINE = 60


def _parse_escape(seq: bytes) -> str:
    """Classify an accumulating escape sequence (starts with ``\\x1b``).

    Returns ``"incomplete"`` while more bytes are needed, a known action name
    (``"left"`` / ``"up"`` / ...), or ``"discard"`` for a complete-but-unhandled
    sequence (swallowed, never echoed).
    """
    if len(seq) < 2:
        return "incomplete"
    if seq[1:2] not in (b"[", b"O"):
        return "discard"  # ESC + non-CSI/SS3 — not an editing key
    if len(seq) < 3:
        return "incomplete"
    if 0x40 <= seq[-1] <= 0x7E:  # CSI/SS3 final byte → sequence complete
        return _CSI_ACTIONS.get(bytes(seq[2:]), "discard")
    return "incomplete"  # still collecting parameter bytes


def _consume_escape(esc: bytearray, byte: bytes) -> str:
    """Feed one byte through the escape-sequence collector (#350, ex-#343 defer).

    ``esc`` is the caller-owned in-flight buffer (empty = no escape pending).
    An ESC byte (re)starts collection, abandoning any partial sequence.
    Returns:

    - ``"pass"`` — the byte is not part of an escape; the caller must process it
      on the normal path in the SAME iteration (a lone ESC or a control byte
      mid-CSI abandons the sequence without swallowing this byte);
    - ``"consumed"`` — swallowed (collecting, discarded, or maxlen-dropped);
    - an action name (``"left"`` / ``"up"`` / ...) — the sequence completed. The
      caller decides whether to apply it (main loop) or swallow it (challenge
      answer).
    """
    if byte == b"\x1b":
        esc.clear()  # (re)start; abandon any partial sequence
        esc += b"\x1b"
        return "consumed"
    if not esc:
        return "pass"
    if len(esc) == 1 and byte not in (b"[", b"O"):
        esc.clear()
        return "pass"  # lone ESC: reprocess this byte on the normal path
    if b"\x20" <= byte <= b"\x7e":  # a CSI/SS3 continuation byte
        esc += byte
        action = _parse_escape(bytes(esc))
        if action == "incomplete" and len(esc) < _MAX_ESC_LEN:
            return "consumed"  # still collecting
        esc.clear()
        return "consumed" if action in ("incomplete", "discard") else action
    esc.clear()
    return "pass"  # control byte mid-CSI: reprocess this byte on the normal path


class _LineEditor:
    """The line being typed: buffer + cursor + history, with echo via ``send``.

    For input arriving at the line end (a scraper's whole-line send) ``insert``
    echoes the raw byte and appends — byte-identical to the pre-P3-1 machine. The
    redraw paths (mid-line insert, backspace, cursor, history, completion) only run
    for interactive keys, so the byte-parity goldens are unaffected.
    """

    def __init__(self, send: "Callable[[bytes], None]") -> None:
        self._send = send
        self._line = bytearray()
        self._pos = 0  # cursor byte offset within the line
        # Bounded so a long-lived session's history cannot grow without limit
        # (gemini/claude 1st: drops the oldest entry past _HISTORY_MAX).
        self._history: deque[bytes] = deque(maxlen=_HISTORY_MAX)
        self._hist_idx: int | None = None  # None = editing a fresh (non-history) line
        self._saved = b""  # the in-progress line stashed when browsing history

    @property
    def line_text(self) -> str:
        return self._line.decode("utf-8", errors="replace")

    def insert(self, byte: bytes) -> bool:
        """Insert *byte* at the cursor; returns whether anything was echoed.

        ``False`` = the byte was dropped at the ``_LINE_MAX`` cap (no echo), so
        the caller can skip the backpressure drain for no-op input (#347).
        """
        if len(self._line) >= _LINE_MAX:
            return False  # line cap (#347): drop + no echo, real-device style
        if self._pos == len(self._line):
            self._send(byte)  # fast path: raw echo at end (byte-parity preserved)
            self._line += byte
            self._pos += 1
            return True
        # Mid-line insert (only after a cursor move): echo the tail, then step back.
        self._line[self._pos : self._pos] = byte
        self._pos += 1
        tail = bytes(self._line[self._pos - 1 :])
        self._send(tail)
        self._send(b"\b" * (len(tail) - 1))
        return True

    def backspace(self) -> bool:
        """Delete before the cursor; returns whether anything was echoed."""
        if self._pos == 0:
            return False
        del self._line[self._pos - 1 : self._pos]
        self._pos -= 1
        tail = bytes(self._line[self._pos :])
        self._send(b"\b" + tail + b" ")  # move left, rewrite tail, clear the freed cell
        self._send(b"\b" * (len(tail) + 1))  # cursor back to the edit point
        return True

    def delete(self) -> None:
        if self._pos >= len(self._line):
            return
        del self._line[self._pos : self._pos + 1]
        tail = bytes(self._line[self._pos :])
        self._send(tail + b" ")
        self._send(b"\b" * (len(tail) + 1))

    def cursor_left(self) -> None:
        if self._pos > 0:
            self._pos -= 1
            self._send(b"\b")

    def cursor_right(self) -> None:
        if self._pos < len(self._line):
            self._send(bytes(self._line[self._pos : self._pos + 1]))
            self._pos += 1

    def cursor_home(self) -> None:
        if self._pos:
            self._send(b"\b" * self._pos)
            self._pos = 0

    def cursor_end(self) -> None:
        if self._pos < len(self._line):
            self._send(bytes(self._line[self._pos :]))
            self._pos = len(self._line)

    def _replace_line(self, new: bytes) -> None:
        """Erase the displayed line and draw ``new`` (cursor at end) in one write.

        Cursor to start (``\\b`` * pos) -> overwrite old glyphs with spaces -> back
        to start -> draw ``new``, coalesced into a single ``send`` so a chunking
        transport cannot split the redraw into micro-packets (gemini 2nd#4).
        """
        old_len = len(self._line)
        self._send(b"\b" * self._pos + b" " * old_len + b"\b" * old_len + new)
        self._line = bytearray(new)
        self._pos = len(self._line)

    def set_line(self, new: bytes) -> None:
        """Replace the line (Tab completion).

        An oversized replacement is refused as a no-op rather than truncated —
        a cut command is a *different* command, so completing to it would
        dispatch the wrong thing (#347, 1st round codex #1). This keeps the
        ``_LINE_MAX`` bound intact for the one inflow that does not pass through
        ``insert`` (completion candidates are canonical commands, not client
        bytes; history / ``_saved`` re-entry is built from already-capped lines).
        """
        if len(new) > _LINE_MAX:
            return
        self._replace_line(new)

    def history_prev(self) -> None:
        if not self._history:
            return
        if self._hist_idx is None:
            self._hist_idx = len(self._history)
            self._saved = bytes(self._line)  # stash the fresh line to restore later
        if self._hist_idx > 0:
            self._hist_idx -= 1
            self._replace_line(self._history[self._hist_idx])

    def history_next(self) -> None:
        if self._hist_idx is None:
            return
        if self._hist_idx < len(self._history) - 1:
            self._hist_idx += 1
            self._replace_line(self._history[self._hist_idx])
        else:  # past the newest entry → restore the stashed in-progress line
            self._hist_idx = None
            self._replace_line(self._saved)

    def redraw(self) -> None:
        """Re-emit the current line (cursor preserved) after foreign output."""
        self._send(bytes(self._line))
        back = len(self._line) - self._pos
        if back:
            self._send(b"\b" * back)

    def apply_action(self, action: str) -> None:
        """Dispatch a parsed escape action to the matching edit operation."""
        if action == "left":
            self.cursor_left()
        elif action == "right":
            self.cursor_right()
        elif action == "up":
            self.history_prev()
        elif action == "down":
            self.history_next()
        elif action == "home":
            self.cursor_home()
        elif action == "end":
            self.cursor_end()
        elif action == "delete":
            self.delete()
        # "discard" / unknown: swallow (no echo)

    def take_line(self) -> bytes:
        """Return the finished line and reset; non-blank lines enter history."""
        line = bytes(self._line)
        if line.strip() and (not self._history or self._history[-1] != line):
            self._history.append(line)
        self._line = bytearray()
        self._pos = 0
        self._hist_idx = None
        return line


class _HandlerError(RuntimeError):
    """A command handler (dispatch / challenge complete / Tab completion) raised an
    I/O error. Not a client write failure, so it bypasses the write handler (#379)."""


@contextlib.contextmanager
def _handler_errors(transport: AsyncPushTransport) -> Iterator[None]:
    """Keep a command handler's I/O errors out of the write-failure handler (#379).

    The main loop's ``except transport.io_errors`` is for client I/O: a closed
    connection logs at debug. An I/O error raised by the handler itself (say a
    plugin's ``ConnectionError``) is a server-side failure, so it is re-raised as
    ``_HandlerError`` and reaches the server's "session crashed" handler, which logs
    it with its traceback like any other handler exception.
    """
    try:
        yield
    except transport.io_errors as e:
        raise _HandlerError(f"command handler failed: {e!r}") from e


def _complete(editor: _LineEditor, shell: "PushShell", transport: AsyncPushTransport) -> None:
    """Tab completion over the current-mode command names (#303 P3-1 / P3-2).

    One candidate completes the line (+ a trailing space); several are listed on a
    fresh line and the prompt + line are redrawn; none rings the bell. None of this
    is byte-parity-pinned: the contract rests on a scraper never sending Tab (nor
    BS / ESC). The goldens contain none; a platform that one day embeds a literal
    tab in a command payload would be intercepted here and diverge — out of scope
    (claude 1st#5). The candidate list comes from ``shell.completion_candidates``,
    which P3-2 widened from exact-prefix to leading-token abbreviation while still
    returning whole-line command names, so this driver is unchanged.
    """
    with _handler_errors(transport):
        candidates = shell.completion_candidates(editor.line_text)
    if len(candidates) == 1:
        editor.set_line(candidates[0].encode("utf-8") + b" ")
    elif len(candidates) > 1:
        listing = "  ".join(candidates)
        transport.send(b"\r\n" + listing.encode("utf-8") + b"\r\n" + shell.prompt.encode("utf-8"))
        editor.redraw()
    else:
        transport.send(b"\x07")  # bell — no match


# --------------------------------------------------------------------- paging (#307)
def _resolve_rows(raw: int | None, default_rows: int) -> int | None:
    """Resolve the effective page height from the transport's reported rows (#307).

    ``None`` (no pty / NAWS not negotiated) keeps paging off; a non-positive count
    (pty present but height unknown) falls back to ``default_rows``; a positive
    count is used as-is.
    """
    if raw is None:
        return None
    return raw if raw > 0 else default_rows


async def _emit_paged(
    transport: AsyncPushTransport,
    shell: "PushShell",
    result: "DispatchResult",
    body_lines: list[str],
    rows: int,
    read_byte: "Callable[[], Awaitable[bytes | None]]",
    skip_lf: bool,
) -> bool:
    """Render an over-long response through the ``--More--`` pager (#307 / P3-4).

    Called ONLY when the body genuinely exceeds ``rows`` — the line-count gate in
    the driver keeps every shorter response (incl. a pty scraper's tall pages) on
    the byte-identical ``_render_response`` path, so this never touches the
    byte-parity contract. Returns the carried ``skip_lf`` so the main loop can
    consume the LF/NUL half of a final pager Enter (no phantom blank-line dispatch).

    Wire contract (pinned by ``tests/plugins/test_ssh_paging.py``):

    - First page: held ``\\r\\n`` echo + the first ``rows`` body lines (each
      assembled exactly like ``_render_response`` via ``_assemble_wire``) +
      ``more_prompt`` (no trailing newline), as one write.
    - ``Space`` → erase ``more_prompt`` + next ``rows`` lines + remainder marker;
      ``Enter`` (CR/LF) → erase + next 1 line + remainder marker. The marker is
      ``more_prompt`` while lines remain, else ``result.prompt`` (the completing
      write also ends the pager).
    - ``q``/``Q`` → erase ``more_prompt`` + ``result.prompt``, discarding the rest.
    - EOF (``read_byte`` returns None = client gone mid-pager) → discard, return
      WITHOUT a prompt (the peer is already gone).
    - Continuation keys are never echoed; any other key is ignored (no bell).

    The ``more_prompt`` erase is ``\\b``*N + ``" "``*N + ``\\b``*N with
    N = ``len(more_prompt)``; this is correct because the ``ModelPlatformPaging``
    schema enforces a single-line ASCII ``more_prompt`` (char count == byte count
    == display columns). A wide/CJK prompt would need column-width math and is
    rejected at load instead (wide-prompt support is intentionally out of scope).
    """
    more = shell.more_prompt.encode("utf-8")
    n = len(shell.more_prompt)
    erase = b"\b" * n + b" " * n + b"\b" * n
    total = len(body_lines)
    prompt_bytes = _assemble_wire([result.prompt])

    def _wire(start: int, count: int) -> bytes:
        return _assemble_wire([line + shell.newline for line in body_lines[start : start + count]])

    # First page: held newline echo + first `rows` lines + the pager prompt. The
    # gate guarantees total > rows, so a marker is always due here. Each page is
    # drained before the next key wait so a client that pipelines many page keys in
    # one packet cannot make the outbound buffer grow without bound — same
    # backpressure the main loop applies per response (gemini 1st#1).
    transport.send(_assemble_wire(["\r\n"]) + _wire(0, rows) + more)
    await transport.drain()
    sent = rows

    while sent < total:
        byte = await read_byte()
        if byte is None:
            return skip_lf  # client gone mid-pager: discard the rest, send no prompt
        # Classify against the shared terminator machine (#350). A NUL or the LF
        # half of a preceding CR (the launching command's CR-LF on entry, or a
        # prior pager Enter's) is dropped — read from the SAME stream so a
        # cross-chunk split cannot mistake it for a fresh pager key.
        event, skip_lf = _consume_terminator(byte, skip_lf, transport.nul_resets_skip_lf)
        if event == "drop":
            continue
        if event == "line":
            count = 1  # pager Enter (skip_lf already re-armed for a CR by the step fn)
        elif byte == b" ":
            count = min(rows, total - sent)
        elif byte in (b"q", b"Q"):
            transport.send(erase + prompt_bytes)
            await transport.drain()
            return skip_lf
        else:
            continue  # ignore any other key (no echo, no bell, no advance)
        body = _wire(sent, count)
        sent += count
        trailing = more if sent < total else prompt_bytes
        transport.send(erase + body + trailing)
        await transport.drain()
    return skip_lf


# ------------------------------------------------- credential reader helpers (shared)
# Used by both credential readers: `_read_challenge_line` just below (#338/#347)
# and `_async_read_line`, the pre-auth login reader further down (#269).
#: Longest client-supplied credential fragment echoed into a log record. The cap
#: lets a username run to `_LINE_MAX`, and a failed login logs it, so clip it
#: rather than spilling 4 KB of attacker text into the operator's log (#269).
_LOG_CLIP = 64


def _clip(text: str) -> str:
    """Shorten *text* for a log record (see ``_LOG_CLIP``)."""
    return text if len(text) <= _LOG_CLIP else text[:_LOG_CLIP] + "…"


async def _accept_capped_byte(transport: AsyncPushTransport, buf: bytearray, byte: bytes, *, echo: bool) -> bool:
    """Buffer one client byte under the ``_LINE_MAX`` cap, echoing what it keeps.

    The single inflow gate behind both credential readers — the challenge answer
    (#347) and the in-band login (#269) — so the bound and the echo backpressure
    stay identical across them, the way ``_consume_terminator`` keeps their
    terminator handling identical (#350).

    Returns whether the byte was kept. ``False`` means the line was already at the
    cap, which the login reader turns into an authentication failure rather than
    letting a truncated credential compare equal to a shorter configured one
    (#269, codex 1st#3). The challenge answer reader ignores the result and keeps
    truncating — that is the behaviour #347 shipped, and changing it is a separate
    decision from this bound.

    Past the cap the byte is dropped unechoed (the editor's "ignored, no bell"
    convention) and costs no ``drain`` await, so a CR-less flood is free. The
    caller keeps reading either way: the terminator machine runs ahead of this,
    so a capped line still submits on CR/LF. ``drain`` writes nothing, so the
    wire byte stream is unchanged — it only paces a client that stopped reading.
    """
    if len(buf) >= _LINE_MAX:
        return False  # at the cap: drop it, echo nothing, and spend no drain await
    buf += byte
    if echo:
        transport.send(byte)
        await transport.drain()
    return True


# --------------------------------------------------------------------- challenge (#338)
async def _read_challenge_line(
    transport: AsyncPushTransport,
    read_byte: "Callable[[], Awaitable[bytes | None]]",
    skip_lf: bool,
    *,
    echo: bool,
) -> tuple[str | None, bool]:
    """Read one challenge answer line from the shared byte source (#338 / §4).

    Shares the ``_consume_terminator`` / ``_consume_escape`` step functions with
    the main loop (#350) but never runs the line editor: an answer must not enter
    history nor Tab-complete, and a password (``echo=False``) must never reach the
    wire. Escape sequences (arrow keys) are swallowed so they cannot land in the
    answer. The terminating CR/LF is NOT echoed — the held ``\\r\\n`` of the
    following ``_render_response`` supplies the answer line's newline (the
    main-loop held-echo principle), so exactly one ``\\r\\n`` reaches the wire per
    Enter. Returns ``(answer, next_skip_lf)``, or ``(None, skip_lf)`` on an EOF
    (peer gone mid-challenge). The answer shares the ``_LINE_MAX`` bound (#347):
    past it a byte is dropped unechoed, while backspace and the terminating
    CR/LF keep working.
    """
    buf = bytearray()
    esc = bytearray()
    while True:
        byte = await read_byte()
        if byte is None:
            return None, skip_lf  # EOF mid-challenge
        # Swallow an escape sequence (cursor / history keys) so it neither lands in
        # the answer buffer nor echoes; a "pass" verdict means process this byte on
        # the normal path below (shared step functions with the main loop, #350).
        if _consume_escape(esc, byte) != "pass":
            continue
        event, skip_lf = _consume_terminator(byte, skip_lf, transport.nul_resets_skip_lf)
        if event == "drop":
            continue
        if event == "line":
            # No terminator echo: the following `_render_response` held `\r\n` is it.
            return buf.decode("utf-8", errors="replace"), skip_lf
        if byte in (b"\x08", b"\x7f"):
            if buf:
                del buf[-1:]
                if echo:
                    transport.send(b"\b \b")  # erase one echoed char (confirm only)
                    await transport.drain()
            continue
        await _accept_capped_byte(transport, buf, byte, echo=echo)


async def _run_challenge(
    transport: AsyncPushTransport,
    complete: "Callable[[PendingChallenge, str], Awaitable[DispatchResult]]",
    pending: "PendingChallenge",
    read_byte: "Callable[[], Awaitable[bytes | None]]",
    skip_lf: bool,
) -> tuple["DispatchResult | None", bool]:
    """Run one challenge sub-prompt: prompt -> read answer -> complete (#338 / §4).

    Driver sub-phase, sibling of ``_emit_paged``: it pulls from the SAME
    ``read_byte`` source so an answer pipelined into the launching command's recv
    chunk is not lost. Sends the held ``\\r\\n`` (the launching command's Enter
    echo) + the challenge prompt through ``_assemble_wire`` — the LF->CRLF / NUL
    normalization boundary every wire write crosses — reads the answer (echo per
    ``pending.echo``), and hands it to ``complete`` (the bounded-executor
    ``complete_challenge``). Returns ``(result, next_skip_lf)``; on an EOF
    mid-challenge returns ``(None, skip_lf)`` so the main loop ends the session
    WITHOUT rendering — a synthesized close result would leak a stray ``\\r\\n``
    through ``_render_response``'s close path.
    """
    transport.send(_assemble_wire(["\r\n", pending.prompt_text]))
    await transport.drain()
    entered, skip_lf = await _read_challenge_line(transport, read_byte, skip_lf, echo=pending.echo)
    if entered is None:
        return None, skip_lf  # EOF mid-challenge: send nothing, end the session
    with _handler_errors(transport):
        result = await complete(pending, entered)
    return result, skip_lf


async def run_async_push_session(
    transport: AsyncPushTransport,
    shell: "PushShell",
    dispatch: Callable[[str], Awaitable["DispatchResult"]],
    *,
    complete: "Callable[[PendingChallenge, str], Awaitable[DispatchResult]] | None" = None,
    initial_skip_lf: bool = False,
    editing: bool = False,
) -> None:
    """Drive one client session with async push dispatch (#297 Stage 2, §3a).

    The wire state machine is: regular char = immediate echo; line terminator =
    held ``\\r\\n`` echo + body + prompt in one write (the wire assembly lives in
    ``_render_intro`` / ``_render_response``). It is event-driven, not a blocking
    loop:

    - the read is ``await transport.recv(...)`` (event-driven) so the event-loop
      thread is free between bytes;
    - ``shell.dispatch`` runs via the injected ``dispatch`` coroutine (bounded
      executor), so a slow handler does not block the loop (§2a);
    - shutdown is propagated by the transport closing (``recv`` -> ``b""`` / an
      ``io_errors`` raise) rather than a polled ``is_running`` flag — the shared
      loop closes the session on stop (§1a).

    **Write-failure policy (§3a, codex/claude 1st):** there is no per-write timeout
    here. asyncssh / telnetlib3 apply backpressure through ``drain`` flow-control,
    so a slow client never produces a write timeout to retry; a real write failure
    surfaces as an ``io_errors`` raise and ends the session, for both echo and
    response. It logs at debug when the connection was closed
    (``transport.disconnect_errors``, #379) and as an error otherwise.

    ``complete`` completes an interactive challenge (#338): when a dispatched
    line returns ``result.challenge``, the driver runs ``_run_challenge`` (prompt +
    answer read) then renders ``complete``'s result instead. It is the
    bounded-executor ``complete_challenge`` closure; None (test fakes with no
    challenge data) closes the session loudly if a challenge ever fires.

    ``initial_skip_lf`` consumes a trailing LF/NUL left by a preceding channel
    login (auth_none).

    ``editing`` (SSH=True, Telnet=False, #303 P3-1) enables in-band line editing —
    cursor moves, history, backspace, Tab — driven by the :class:`_LineEditor`.
    These fire ONLY on interactive keys a scraper never sends; regular characters
    and the CR/LF/NUL terminators are echoed/handled byte-for-byte as before, so the
    byte-parity goldens hold whether editing is on or off.
    """
    try:
        transport.send(_render_intro(shell))
        await transport.drain()
    except transport.io_errors:
        log.debug("async_session [%s] intro write closed", transport.name)
        return

    editor = _LineEditor(transport.send)
    esc = bytearray()  # accumulates an in-flight escape sequence (editing only)
    skip_lf = initial_skip_lf

    # Single input source (#307). The main loop AND the `--More--` pager both pull
    # bytes from `read_byte`, so a pager key pipelined into the same recv chunk is
    # never lost nor double-processed (the for-range loop this replaced could not
    # share its un-consumed chunk tail with `_emit_paged`). A recv-side disconnect
    # is caught here and surfaced as a clean read-closed (None); a write-side
    # io_errors still raises out of the per-byte `try` below (its write-side
    # handler) — the two-layer recv/write split the old two handlers kept.
    buf = b""
    buf_pos = 0

    async def read_byte() -> bytes | None:
        nonlocal buf, buf_pos
        if buf_pos >= len(buf):
            try:
                buf = await transport.recv(_READ_CHUNK)
            except transport.io_errors:
                log.debug("async_session [%s] read closed", transport.name)
                return None
            buf_pos = 0
            if not buf:
                return None  # EOF / peer gone
        b = buf[buf_pos : buf_pos + 1]
        buf_pos += 1
        return b

    while True:
        byte = await read_byte()
        if byte is None:
            return  # EOF / read closed (recv error already logged in read_byte)
        try:
            # Interactive escape sequence (cursor / history / delete), via the
            # shared `_consume_escape` step function (#350). A scraper sends no
            # ESC, so editing=False (and a non-editing session) never enters here
            # and the byte falls through to the shared terminator machine. A
            # "pass" verdict means the byte is not (part of) an escape and must be
            # processed on the normal path in the SAME iteration (a lone ESC / a
            # control byte mid-CSI abandons the sequence without swallowing it —
            # claude 2nd#4 / gemini 1st#1).
            if editing:
                verdict = _consume_escape(esc, byte)
                if verdict != "pass":
                    if verdict != "consumed":
                        editor.apply_action(verdict)  # a completed action key
                        # Interactive echo backpressure (#347): the redraw a
                        # cursor/history action emits is flushed before the next
                        # key, so a client that never reads cannot grow the write
                        # buffer without bound. `drain` writes nothing (pacing
                        # only), so the wire byte stream is untouched.
                        await transport.drain()
                    continue  # escape consumed (collecting / applied / discarded)

            # Classify the byte against the shared terminator machine (#350): a NUL
            # (never echoed/buffered) and the LF half of a CR LF are dropped.
            event, skip_lf = _consume_terminator(byte, skip_lf, transport.nul_resets_skip_lf)
            if event == "drop":
                continue

            if event == "line":
                # errors="replace" keeps malformed UTF-8 from crashing the
                # session (gemini#2).
                line = editor.take_line().decode("utf-8", errors="replace")
                with _handler_errors(transport):
                    result = await dispatch(line)
                # Interactive challenge (#338 / §4): a `challenge:` command holds
                # its transition and returns a `PendingChallenge`. Run the sub-prompt
                # (prompt + answer read from the SAME `read_byte`) then render
                # `complete`'s result instead. An EOF mid-challenge returns None —
                # end the session without rendering (no stray `\r\n`). This is BEFORE
                # the paging gate so `complete`'s (short) result flows through it
                # normally; `skip_lf` carries the answer line's CR half out.
                if result.challenge is not None:
                    if complete is None:
                        log.error(
                            "async_session [%s] challenge fired but no complete callable is wired; closing",
                            transport.name,
                        )
                        return
                    result, skip_lf = await _run_challenge(transport, complete, result.challenge, read_byte, skip_lf)
                    if result is None:
                        return  # EOF mid-challenge: peer gone, send nothing
                # Line-count gate (#307 / P3-4, keystone): paging is off (no pty /
                # NAWS, or a `disables_paging` command ran), a close / no-body
                # result, or a body that fits → the byte-identical `_render_response`
                # path. Only a body that genuinely overflows `rows` is paged, so the
                # byte-parity goldens never reach `_emit_paged`. `rows` is computed
                # (a pty/NAWS syscall) only for a renderable body (close / empty /
                # paging-disabled lines skip it, claude 1st#4); `body_lines` is split
                # only when paging is possible, so the common non-paged path splits
                # the body once in `_render_response` rather than twice (gemini 2nd#2).
                rows = (
                    None
                    if result.close or result.body is None or shell.paging_disabled
                    else _resolve_rows(transport.page_rows(), shell.page_default_rows)
                )
                if rows is None or len(body_lines := str(result.body).splitlines()) <= rows:
                    transport.send(_render_response(shell, result))
                    await transport.drain()
                else:
                    # `_emit_paged` carries skip_lf in/out so the LF/NUL half of a
                    # final pager Enter is consumed by the main loop, not dispatched
                    # as a phantom blank line. It drains each page itself, so no
                    # drain is needed here (claude 2nd nit).
                    skip_lf = await _emit_paged(transport, shell, result, body_lines, rows, read_byte, skip_lf)
                if result.close:
                    return
            elif editing and byte in (b"\x08", b"\x7f"):
                if editor.backspace():
                    await transport.drain()  # echo backpressure (#347), see above
            elif editing and byte == b"\t":
                _complete(editor, shell, transport)
                await transport.drain()  # echo backpressure (#347), see above
            else:
                # Regular character: immediate raw echo at the line end
                # (interactive latency + byte-parity unchanged — `drain` writes
                # nothing, it only paces a client that stopped reading, #347).
                # The drain is gated on "echoed something" so a CR-less flood
                # past the line cap costs no await per dropped byte (1st round
                # codex #4).
                if editor.insert(byte):
                    await transport.drain()
        except transport.io_errors as e:
            # A client that closes right after its last line (netmiko's cleanup
            # sends `exit` then disconnects) makes the echo / response write fail.
            # That is a normal disconnect, not a server fault, so it logs at debug
            # like the read side (#379). Any other I/O failure stays an error.
            # Handler errors never get here (`_handler_errors`).
            if isinstance(e, transport.disconnect_errors):
                log.debug("async_session [%s] connection closed during write: %s", transport.name, e)
            else:
                log.error("async_session [%s] client write error: %s", transport.name, e)
            return


async def _async_read_line(transport: AsyncPushTransport, *, echo: bool, skip_lf: bool) -> tuple[str, bool, bool]:
    """Read one line byte-by-byte for the in-band login.

    Returns ``(line without trailing CR/LF, next_skip_lf, overflowed)``; a CR sets
    ``next_skip_lf=True`` so the next read consumes the LF half of a CR LF pair.
    Reads one byte per ``recv`` (login is short and not perf-critical, so this
    avoids a leftover-buffer between the two reads). EOF returns the partial line.
    The credential is capped at ``_LINE_MAX`` and the echo is drained per byte
    (#269), matching the post-auth editor and challenge reader.

    ``overflowed`` reports that bytes were dropped at the cap, so the caller can
    refuse the credential instead of comparing a truncated one (#269, codex
    1st#3): without it, an over-long input whose first ``_LINE_MAX`` bytes match a
    configured credential of exactly that length would authenticate.
    """
    buf = bytearray()  # bytearray, not bytes: amortised O(1) append (#269)
    overflowed = False
    while True:
        byte = await transport.recv(1)
        if not byte:  # EOF
            return buf.decode("utf-8", errors="replace"), False, overflowed
        # Shared terminator machine (#350): a NUL is always dropped (never echoed
        # nor buffered into the credential), and the LF half of a CR LF is
        # consumed via the carried skip_lf. It runs ahead of the cap below, so a
        # capped line still terminates on CR/LF.
        event, skip_lf = _consume_terminator(byte, skip_lf, transport.nul_resets_skip_lf)
        if event == "drop":
            continue
        if event == "line":
            if echo:
                transport.send(b"\r\n")
            return buf.decode("utf-8", errors="replace"), skip_lf, overflowed
        if not await _accept_capped_byte(transport, buf, byte, echo=echo):
            overflowed = True


async def async_interactive_login(
    transport: AsyncPushTransport,
    username: str,
    password: str,
    *,
    user_prompt: bytes,
    pass_prompt: bytes,
) -> tuple[bool, bool]:
    """Async in-band login (username/password prompts over the data channel).

    Used for auth_none platforms (e.g. Dell PowerConnect) before the shell, and
    for the Telnet in-band login (#297 Stage 3). Returns ``(authenticated,
    skip_lf)``; ``skip_lf`` is forwarded to ``run_async_push_session`` as
    ``initial_skip_lf`` so it consumes the trailing LF/NUL left by the final CR of
    the password line.

    The whole exchange is bounded by ``_LOGIN_DEADLINE`` (#269). The budget lives
    here rather than at the call sites so every caller — current and future —
    inherits it; a timeout returns ``(False, False)``, which drops into the
    close-on-failed-login path the callers already have.

    ``asyncio.timeout`` is used over ``wait_for`` so ``expired()`` can tell the
    deadline apart from a ``TimeoutError`` the transport itself raised — the
    builtin is an ``OSError`` subclass, so a socket ETIMEDOUT surfaces as one too
    (claude 1st#2). A transport-origin one is re-raised for the caller's existing
    I/O handler rather than mislabelled as the login deadline.
    """
    try:
        async with asyncio.timeout(_LOGIN_DEADLINE) as budget:
            return await _interactive_login_body(
                transport,
                username,
                password,
                user_prompt=user_prompt,
                pass_prompt=pass_prompt,
            )
    except TimeoutError:
        if not budget.expired():
            raise  # transport I/O timeout, not our deadline
        log.warning(
            "async_session [%s] login deadline exceeded (%ss), closing session",
            transport.name,
            _LOGIN_DEADLINE,
        )
        return False, False


async def _interactive_login_body(
    transport: AsyncPushTransport,
    username: str,
    password: str,
    *,
    user_prompt: bytes,
    pass_prompt: bytes,
) -> tuple[bool, bool]:
    """Body of :func:`async_interactive_login`, run under its deadline.

    Each prompt is ``send``-buffered without an explicit ``drain``; the prompt
    still reaches the client because the following ``await _async_read_line``
    yields to the loop, which flushes the (small) write before the read blocks for
    input. The single ``drain`` after the closing ``\\r\\n`` provides the one
    backpressure point.
    """
    transport.send(user_prompt)
    entered_user, skip_lf, user_over = await _async_read_line(transport, echo=True, skip_lf=False)
    transport.send(pass_prompt)
    entered_pass, skip_lf, pass_over = await _async_read_line(transport, echo=False, skip_lf=skip_lf)
    transport.send(b"\r\n")
    await transport.drain()
    # An over-long credential is refused outright (#269): comparing the truncated
    # prefix would let a longer input authenticate against a configured value of
    # exactly _LINE_MAX bytes.
    authenticated = not (user_over or pass_over) and entered_user == username and entered_pass == password
    log.debug(
        "async_session.async_interactive_login [%s] %s for user %s",
        transport.name,
        "succeeded" if authenticated else "failed",
        _clip(entered_user),
    )
    return authenticated, skip_lf
