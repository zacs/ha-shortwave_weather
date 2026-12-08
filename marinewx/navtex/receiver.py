"""One NAVTEX channel: demodulator -> SITOR-B -> assembler."""

from __future__ import annotations

from .assembler import Assembler, NavtexCopy
from .demod import NavtexDemod
from .sitor import SitorBDecoder


class NavtexReceiver:
    def __init__(self, fs: float, on_copy, freq_hz: float | None = None, signal_lost_s: float = 15.0,
                 snr_fn=None) -> None:
        self.freq_hz = freq_hz
        self.demod = NavtexDemod(fs)
        self.fec = SitorBDecoder()
        self.asm = Assembler(on_copy, freq_hz=freq_hz, signal_lost_s=signal_lost_s, snr_fn=snr_fn)

    def feed(self, y, t_end: float) -> None:
        soft, times = self.demod.process(y, t_end)
        for ev in self.fec.feed(soft, times):
            self.asm.push(ev)
        self.asm.tick(t_end)

    def close(self, reason: str = "capture_stopped") -> None:
        for ev in self.fec.flush():
            self.asm.push(ev)
        self.asm.close(reason)

    @property
    def busy(self) -> bool:
        return self.asm.busy

    def status(self) -> dict:
        s = {"freq_hz": self.freq_hz, "afc_hz": round(self.demod.afc_hz, 1),
             "bit_confidence": round(self.demod.confidence, 2)}
        s.update(self.fec.status())
        s.update(self.asm.status())
        return s


__all__ = ["NavtexReceiver", "NavtexCopy"]
