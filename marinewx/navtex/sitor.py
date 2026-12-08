"""SITOR-B (CCIR 476 FEC) decoder: soft bits -> characters.

Each character is sent in a DX slot and repeated in the RX slot five slots
later. The decoder:

* **searches** every 7-bit offset and both polarities for a window of slots
  that are nearly all valid (four ones), then picks the slot parity (which
  slots are DX) from DX/RX repeats and the phasing pattern;
* while **locked**, cuts one slot every 7 bits. Whenever the slots ahead go
  bad, it tries realigning by ±1..3 bits and either polarity, and switches only
  where the new alignment is better from this slot on (a clock slip). The
  parity is re-checked every window;
* combines DX and RX: a valid copy wins, two valid copies that differ are
  settled by soft confidence, two invalid copies give an error (`None`);
* drops back to searching after about 5 s of bad slots.

Nothing is emitted while searching, so noise produces no characters.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import ccir476 as C

LOOK = 24  # slots of lookahead used to judge the alignment
_WEIGHTS = (1 << np.arange(7)).astype(np.int64)
_UNLOCK_SLOTS = 72  # ~5 s of bad lookahead


@dataclass
class CharEvent:
    kind: str  # "char" | "phasing" | "idle" | "lost"
    code: int | None = None  # for "char": None = both copies invalid
    t: float = 0.0
    dx_ok: bool = False
    rx_ok: bool = False
    agree: bool = False


class SitorBDecoder:
    def __init__(self) -> None:
        self.soft = np.zeros(0, dtype=np.float32)
        self.times = np.zeros(0)
        self.base = 0  # absolute index of soft[0]
        self.locked = False
        self.pos = 0  # absolute bit index of the next slot
        self.pol = 1.0
        self.slot = 0  # slot counter since lock
        self.dx_parity = 0
        self.dx_store: dict[int, tuple[int, bool, float]] = {}
        self.bad_run = 0
        self.synced = False  # set by the first pair whose two copies agree
        self.slips = 0
        self.locks = 0
        self.slots_valid = 0
        self.slots_total = 0

    # ------------------------------------------------------------ helpers
    def _slots(self, start: int, n: int, pol: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        i0 = start - self.base
        seg = self.soft[i0: i0 + 7 * n] * pol
        n = len(seg) // 7
        seg = seg[: 7 * n].reshape(n, 7)
        bits = (seg > 0).astype(np.int64)
        codes = bits @ _WEIGHTS
        valid = bits.sum(axis=1) == 4
        conf = np.abs(seg).min(axis=1)
        return codes, valid, conf

    def _avail(self) -> int:
        return self.base + len(self.soft)

    @staticmethod
    def _parity_scores(codes: np.ndarray, valid: np.ndarray) -> list[int]:
        """Evidence that even (0) or odd (1) slots of the window are DX."""
        sc = [0, 0]
        n = len(codes)
        for s in range(n - 1):
            p = s % 2
            if s + 5 < n and valid[s] and codes[s] == codes[s + 5] and codes[s] != C.ALPHA:
                sc[p] += 1
            if valid[s] and valid[s + 1] and codes[s] == C.RQ and codes[s + 1] == C.ALPHA:
                sc[p] += 1
        return sc

    # ------------------------------------------------------------ main
    def feed(self, soft: np.ndarray, times: np.ndarray) -> list[CharEvent]:
        if len(soft):
            self.soft = np.concatenate((self.soft, soft.astype(np.float32)))
            self.times = np.concatenate((self.times, times))
        out: list[CharEvent] = []
        while True:
            if self.locked:
                if self._avail() < self.pos + 7 * LOOK:
                    break
                self._step_locked(out)
            else:
                if self._avail() < self.pos + 7 * LOOK + 7:
                    break
                self._step_search(out)
        keep = min(self.pos, self._avail()) - 7 - self.base
        if keep > 0:
            self.soft = self.soft[keep:]
            self.times = self.times[keep:]
            self.base += keep
        return out

    def flush(self) -> list[CharEvent]:
        """Decode the slots left at the end of a stream (no lookahead)."""
        out: list[CharEvent] = []
        if self.locked:
            while self._avail() >= self.pos + 7:
                codes, valid, conf = self._slots(self.pos, 1, self.pol)
                self._handle_slot(int(codes[0]), bool(valid[0]), float(conf[0]), self._time(self.pos + 6), out)
                self.pos += 7
                self.slot += 1
        return out

    def _time(self, abs_bit: int) -> float:
        i = min(max(abs_bit - self.base, 0), len(self.times) - 1)
        return float(self.times[i]) if len(self.times) else 0.0

    def _step_search(self, out: list[CharEvent]) -> None:
        best = (0.0, 0, 1.0)
        for o in range(7):
            for pol in (1.0, -1.0):
                _, valid, _ = self._slots(self.pos + o, LOOK, pol)
                v = float(valid.mean())
                if v > best[0]:
                    best = (v, o, pol)
        v, o, pol = best
        if v >= 0.8:
            codes, valid, _ = self._slots(self.pos + o, LOOK, pol)
            sc = self._parity_scores(codes, valid)
            p = 0 if sc[0] >= sc[1] else 1
            if sc[p] >= 3 and sc[p] >= sc[1 - p] + 2:
                self.locked = True
                self.pos += o
                self.pol = pol
                self.slot = 0
                self.dx_parity = p
                self.dx_store.clear()
                self.bad_run = 0
                self.locks += 1
                self.synced = False
                return
        self.pos += 7

    def _step_locked(self, out: list[CharEvent]) -> None:
        codes, valid, conf = self._slots(self.pos, LOOK, self.pol)
        v = float(valid.mean())
        if not valid[0] or v < 0.75:
            self._try_realign(valid)
            codes, valid, conf = self._slots(self.pos, LOOK, self.pol)
            v = float(valid.mean())
        if self.slot % LOOK == 0:
            sc = self._parity_scores(codes, valid)
            cur = (self.dx_parity - self.slot) % 2  # window index parity that is DX
            if sc[1 - cur] >= sc[cur] + 3:
                self.dx_parity ^= 1
                self.dx_store.clear()
        self.bad_run = self.bad_run + 1 if v < 0.4 else 0
        if self.bad_run >= _UNLOCK_SLOTS:
            self.locked = False
            self.dx_store.clear()
            out.append(CharEvent("lost", t=self._time(self.pos)))
            return
        self.slots_total += 1
        self.slots_valid += int(valid[0])
        self._handle_slot(int(codes[0]), bool(valid[0]), float(conf[0]),
                          self._time(self.pos + 6), out)
        self.pos += 7
        self.slot += 1

    def _try_realign(self, valid_now: np.ndarray) -> None:
        cum_old = np.concatenate(([0], np.cumsum(valid_now)))
        best = None
        for d in (-3, -2, -1, 1, 2, 3, 0):
            for pol in (self.pol, -self.pol):
                if d == 0 and pol == self.pol:
                    continue
                if self.pos + d < self.base:
                    continue
                _, vn, _ = self._slots(self.pos + d, LOOK, pol)
                if len(vn) < LOOK:
                    continue
                total = int(vn.sum())
                # best split: old alignment for slots < s, new from s
                cum_new_rev = np.concatenate((np.cumsum(vn[::-1])[::-1], [0]))
                split = int(np.argmax(cum_old[: len(vn) + 1] + cum_new_rev))
                if split == 0 and total >= 0.75 * LOOK and total >= int(valid_now.sum()) + 4:
                    if best is None or total > best[0]:
                        best = (total, d, pol)
        if best is not None:
            _, d, pol = best
            self.pos += d
            self.pol = pol
            self.slips += 1

    def _handle_slot(self, code: int, valid: bool, conf: float, t: float, out: list[CharEvent]) -> None:
        rel = self.slot - self.dx_parity
        if rel % 2 == 0:  # DX slot of pair j carries c[j]
            self.dx_store[rel // 2] = (code, valid, conf)
            return
        j = (rel - 1) // 2 - 2  # RX slot of pair j+2 repeats c[j]
        dx = self.dx_store.pop(j, None)
        for k in [k for k in self.dx_store if k < j - 4]:
            del self.dx_store[k]
        if dx is None:
            return  # its DX copy came before the lock
        ev = self._combine(dx, (code, valid, conf), t)
        if not self.synced:
            # The lock window may start with a few noise slots: say nothing
            # until a pair is confirmed by both of its copies.
            if not (ev.dx_ok and ev.rx_ok and (ev.agree or ev.kind == "phasing")):
                return
            self.synced = True
        out.append(ev)

    @staticmethod
    def _combine(dx: tuple[int, bool, float], rx: tuple[int, bool, float], t: float) -> CharEvent:
        c1, v1, f1 = dx
        c2, v2, f2 = rx
        if v1 and v2:
            if c1 == c2:
                code, agree = c1, True
            elif {c1, c2} == {C.RQ, C.ALPHA}:
                return CharEvent("phasing", t=t, dx_ok=True, rx_ok=True)
            else:
                code, agree = (c1 if f1 >= f2 else c2), False
        elif v1:
            code, agree = c1, False
        elif v2:
            code, agree = c2, False
        else:
            return CharEvent("char", None, t, False, False, False)
        if code in (C.ALPHA, C.BETA, C.CHAR32):
            return CharEvent("idle", t=t, dx_ok=v1, rx_ok=v2, agree=agree)
        if code == C.RQ:
            return CharEvent("phasing", t=t, dx_ok=v1, rx_ok=v2, agree=agree)
        return CharEvent("char", code, t, v1, v2, agree)

    def status(self) -> dict:
        return {"locked": self.locked, "slips": self.slips, "locks": self.locks,
                "slot_valid_rate": round(self.slots_valid / self.slots_total, 3) if self.slots_total else None}
