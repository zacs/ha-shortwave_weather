"""NAVTEX message assembly from SITOR-B character events.

Headers and end markers are matched on the 7-bit codes, so a lost shift code
cannot hide them. A header is `ZCZC` (at most one wrong character), optional
spaces/shift codes, B1 (A–X), B2 (A–Z), optional shift codes and two digits
B3B4. It is only accepted when at least 75 % of the last 20 characters were
valid and at least half of the last 12 had matching DX and RX copies: noise
never makes a header.

A message ends at `NNNN` (three of four, the fourth an error), at a new
header, after 15 s without a character whose two copies agree (noise almost
never produces one; the text is cut back to the last such character), at a capture stop or at the size cap.
All but the first are marked incomplete. Text outside messages with a good
valid rate is kept as a fragment.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass, field

from . import ccir476 as C
from .sitor import CharEvent

ZCZC = [C.CODE["Z"], C.CODE["C"], C.CODE["Z"], C.CODE["C"]]
N_CODE = C.CODE["N"]
B1_CODES = {C.CODE[ch]: ch for ch in "ABCDEFGHIJKLMNOPQRSTUVWX"}
B2_CODES = {C.CODE[ch]: ch for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
_SKIP_BEFORE_B1 = frozenset((C.SPACE, C.LTRS, C.FIGS))
_SKIP_BEFORE_B3 = frozenset((C.LTRS, C.FIGS))
RATE_WINDOW = 20
HEADER_MIN_RATE = 0.75
AGREE_WINDOW = 12
HEADER_MIN_AGREE = 0.5


@dataclass
class NavtexCopy:
    kind: str  # "message" | "fragment"
    started_at: float
    ended_at: float
    codes: list = field(default_factory=list)
    b1: str = ""
    b2: str = ""
    serial: str = ""
    text: str = ""
    errors: int = 0
    length: int = 0
    error_rate: float = 0.0
    complete: bool = False
    end_reason: str = ""
    freq_hz: float | None = None
    snr_db: float | None = None

    @property
    def msg_id(self) -> str:
        return f"{self.b1}{self.b2}{self.serial}"

    def to_record(self) -> dict:
        d = {k: getattr(self, k) for k in ("kind", "started_at", "ended_at", "b1", "b2", "serial", "text",
                                           "errors", "length", "error_rate", "complete", "end_reason",
                                           "freq_hz", "snr_db")}
        return d


def finalize_text(codes: list, shift: str = "L") -> tuple[str, int, int]:
    """Codes -> (normalized text, errors, length)."""
    text = C.normalize_text(C.codes_to_text(codes, shift))
    errors = text.count("*")
    length = sum(1 for ch in text if ch not in "\n")
    return text, errors, length


class Assembler:
    def __init__(self, on_copy, freq_hz: float | None = None, signal_lost_s: float = 15.0,
                 max_chars: int = 10000, min_fragment_chars: int = 20, max_fragment_error_rate: float = 0.3,
                 snr_fn=None) -> None:
        self.on_copy = on_copy
        self.freq_hz = freq_hz
        self.signal_lost_s = signal_lost_s
        self.max_chars = max_chars
        self.min_fragment_chars = min_fragment_chars
        self.max_fragment_error_rate = max_fragment_error_rate
        self.snr_fn = snr_fn
        self.window: collections.deque = collections.deque(maxlen=RATE_WINDOW)
        self.agree_window: collections.deque = collections.deque(maxlen=AGREE_WINDOW)
        self.msg: NavtexCopy | None = None
        self.header_shift = "L"
        self.frag: list = []
        self.frag_start = 0.0
        self.last_good_t: float | None = None
        self.last_good_len = 0  # length of the open buffer when signal was last good
        self.last_t = 0.0
        self.headers = 0
        self.messages = 0
        self.fragments = 0

    # ------------------------------------------------------------ state
    @property
    def busy(self) -> bool:
        """A message is open (header seen, no end yet)."""
        return self.msg is not None

    @property
    def rate(self) -> float:
        return sum(self.window) / len(self.window) if self.window else 0.0

    def status(self) -> dict:
        return {"receiving": self.msg.msg_id if self.msg else None,
                "valid_rate": round(self.rate, 2) if self.window else None,
                "headers": self.headers, "messages": self.messages, "fragments": self.fragments}

    def _buf(self) -> list:
        return self.msg.codes if self.msg else self.frag

    # ------------------------------------------------------------ input
    def push(self, ev: CharEvent) -> None:
        self.last_t = ev.t
        if ev.kind == "lost":
            return
        if ev.kind in ("phasing", "idle"):
            self.window.append(1)
            if ev.dx_ok and ev.rx_ok:
                self._note_good(ev.t)
            if ev.kind == "phasing" and self.msg is None:
                self._end_fragment(ev.t, "phasing")
            return
        code = ev.code
        self.window.append(1 if code is not None else 0)
        self.agree_window.append(1 if ev.agree else 0)
        buf = self._buf()
        if not buf and self.msg is None:
            self.frag_start = ev.t
        buf.append(code)
        if ev.agree:
            self._note_good(ev.t)
        hdr = self._match_header(buf) if code in C.DIGIT_CODES else None
        if hdr is not None:
            start, b1, b2, serial, shift = hdr
            self._start_message(buf, start, b1, b2, serial, shift, ev.t)
            return
        if self.msg is not None:
            if self._match_end(self.msg.codes):
                del self.msg.codes[-4:]
                self._end_message(ev.t, "nnnn", complete=True)
            elif len(self.msg.codes) >= self.max_chars:
                self._end_message(ev.t, "size_cap", complete=False)
        elif len(self.frag) >= self.max_chars:
            self._end_fragment(ev.t, "size_cap")

    def tick(self, now: float) -> None:
        """Called regularly with stream time: ends text after signal loss."""
        if self.last_good_t is None:
            return
        if now - self.last_good_t > self.signal_lost_s and (self.msg is not None or self.frag):
            self._truncate_to_good()
            if self.msg is not None:
                self._end_message(now, "signal_lost", complete=False)
            else:
                self._end_fragment(now, "signal_lost")
            self.last_good_t = None

    def close(self, reason: str = "capture_stopped") -> None:
        if self.msg is not None:
            self._truncate_to_good()
            self._end_message(self.last_t, reason, complete=False)
        elif self.frag:
            self._truncate_to_good()
            self._end_fragment(self.last_t, reason)
        self.window.clear()
        self.agree_window.clear()
        self.last_good_t = None

    # ------------------------------------------------------------ matching
    def _note_good(self, t: float) -> None:
        """A character whose DX and RX copies agree: noise almost never does that."""
        self.last_good_t = t
        self.last_good_len = len(self._buf())

    def _match_header(self, buf: list):
        """Return (start index, b1, b2, serial, shift after header) if buf ends in a header."""
        if self.rate < HEADER_MIN_RATE or len(self.window) < 12:
            return None
        if sum(self.agree_window) < HEADER_MIN_AGREE * AGREE_WINDOW:
            return None
        n = len(buf)
        if n < 8:
            return None
        b4, b3 = buf[-1], buf[-2]
        if b3 not in C.DIGIT_CODES or b4 not in C.DIGIT_CODES:
            return None
        i = n - 3
        shift = "L"
        while i >= 0 and buf[i] in _SKIP_BEFORE_B3 and n - 3 - i < 2:
            i -= 1
        if i < 1:
            return None
        b2, b1 = buf[i], buf[i - 1]
        if b2 not in B2_CODES or b1 not in B1_CODES:
            return None
        j = i - 2
        skipped = 0
        while j >= 0 and buf[j] in _SKIP_BEFORE_B1 and skipped < 3:
            j -= 1
            skipped += 1
        if j < 3:
            return None
        cand = buf[j - 3: j + 1]
        wrong = sum(1 for a, b in zip(cand, ZCZC) if a != b)
        if wrong > 1:
            return None
        # shift state after the header: the last shift code inside it
        for c in buf[j + 1:]:
            if c == C.FIGS:
                shift = "F"
            elif c == C.LTRS:
                shift = "L"
        return j - 3, B1_CODES[b1], B2_CODES[b2], C.DIGIT_CODES[b3] + C.DIGIT_CODES[b4], shift

    @staticmethod
    def _match_end(codes: list) -> bool:
        if len(codes) < 4:
            return False
        tail = codes[-4:]
        hits = sum(1 for c in tail if c == N_CODE)
        if hits == 4:
            return True
        return hits == 3 and any(c is None for c in tail) and tail[-1] == N_CODE

    # ------------------------------------------------------------ outputs
    def _start_message(self, buf: list, start: int, b1: str, b2: str, serial: str, shift: str, t: float) -> None:
        self.headers += 1
        before = buf[:start]
        if self.msg is not None:
            self.msg.codes = before
            self._end_message(t, "new_header", complete=False)
        else:
            self.frag = before
            self._end_fragment(t, "header")
        self.msg = NavtexCopy("message", started_at=t, ended_at=t, b1=b1, b2=b2, serial=serial,
                              freq_hz=self.freq_hz)
        self.header_shift = shift
        self.last_good_len = 0
        self.last_good_t = t

    def _truncate_to_good(self) -> None:
        buf = self._buf()
        del buf[self.last_good_len:]
        while buf and (buf[-1] is None):
            buf.pop()

    def _end_message(self, t: float, reason: str, complete: bool) -> None:
        m = self.msg
        self.msg = None
        if m is None:
            return
        m.text, m.errors, m.length = finalize_text(m.codes, self.header_shift)
        m.error_rate = round(m.errors / m.length, 4) if m.length else 1.0
        m.complete = complete
        m.end_reason = reason
        m.ended_at = t
        m.snr_db = self.snr_fn() if self.snr_fn else None
        self.messages += 1
        self.last_good_len = 0
        self.on_copy(m)

    def _end_fragment(self, t: float, reason: str) -> None:
        codes, self.frag = self.frag, []
        self.last_good_len = 0
        if not codes:
            return
        text, errors, length = finalize_text(codes)
        good = length - errors
        if good < self.min_fragment_chars or (length and errors / length > self.max_fragment_error_rate):
            return
        f = NavtexCopy("fragment", started_at=self.frag_start, ended_at=t, text=text, errors=errors,
                       length=length, error_rate=round(errors / length, 4), end_reason=reason,
                       freq_hz=self.freq_hz, snr_db=self.snr_fn() if self.snr_fn else None)
        self.fragments += 1
        self.on_copy(f)
