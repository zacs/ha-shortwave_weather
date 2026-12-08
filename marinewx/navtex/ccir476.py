"""CCIR 476 / ITU-R M.476 seven-bit code (4 ones, 3 zeros) and ITA2 shifts.

The code table is a fact of the ITU standard (ITU-R M.476, table 1). It is
written here as bit patterns in transmission order (first bit sent first, `1`
= B state). As an integer, the first bit sent is the least significant bit.
All 35 weight-4 patterns are assigned, so a code is valid exactly when it has
four ones.

Figure-shift characters follow ITA2 (ITU-T S.1): J is the bell, S is the
apostrophe. F, G and H are left to national use in ITA2; they are shown as
`!`, `&` and `#`, like most decoders. D (who-are-you) is shown as `$`.
"""

from __future__ import annotations

import re

# letter or function -> pattern, first transmitted bit first
_PATTERNS = {
    "A": "1110001", "B": "0100111", "C": "1011100", "D": "1100101", "E": "0110101",
    "F": "1101100", "G": "1010110", "H": "1001011", "I": "1011001", "J": "1110100",
    "K": "0111100", "L": "1010011", "M": "1001110", "N": "1001101", "O": "1000111",
    "P": "1011010", "Q": "0111010", "R": "1010101", "S": "1101001", "T": "0010111",
    "U": "0111001", "V": "0011110", "W": "1110010", "X": "0101110", "Y": "1101010",
    "Z": "1100011",
    "CR": "0001111", "LF": "0011011", "SPACE": "0011101",
    "LTRS": "0101101", "FIGS": "0110110",
    "ALPHA": "1111000",   # idle signal alpha = phasing signal 1
    "BETA": "1100110",    # idle signal beta
    "RQ": "0110011",      # signal repetition = phasing signal 2
    "CHAR32": "0101011",  # unassigned in ITA2 ("blank")
}

# ITA2 figure case, keyed by the letter on the same code
_FIGURES = {
    "A": "-", "B": "?", "C": ":", "D": "$", "E": "3", "F": "!", "G": "&", "H": "#",
    "I": "8", "J": "\a", "K": "(", "L": ")", "M": ".", "N": ",", "O": "9", "P": "0",
    "Q": "1", "R": "4", "S": "'", "T": "5", "U": "7", "V": "=", "W": "2", "X": "/",
    "Y": "6", "Z": "+",
}


def _to_int(p: str) -> int:
    return sum(int(b) << i for i, b in enumerate(p))


CODE = {name: _to_int(p) for name, p in _PATTERNS.items()}
LTRS, FIGS = CODE["LTRS"], CODE["FIGS"]
ALPHA, BETA, RQ, CHAR32 = CODE["ALPHA"], CODE["BETA"], CODE["RQ"], CODE["CHAR32"]
CR, LF, SPACE = CODE["CR"], CODE["LF"], CODE["SPACE"]

LETTER_OF: dict[int, str] = {CODE[ch]: ch for ch in _FIGURES}
FIGURE_OF: dict[int, str] = {CODE[ch]: fig for ch, fig in _FIGURES.items()}
for _c, _s in ((CR, "\r"), (LF, "\n"), (SPACE, " ")):
    LETTER_OF[_c] = _s
    FIGURE_OF[_c] = _s

CODE_OF_LETTER: dict[str, int] = {s: c for c, s in LETTER_OF.items()}
CODE_OF_FIGURE: dict[str, int] = {s: c for c, s in FIGURE_OF.items() if s not in "\r\n "}
DIGIT_CODES: dict[int, str] = {c: s for c, s in FIGURE_OF.items() if s.isdigit()}
CONTROL = frozenset((LTRS, FIGS, ALPHA, BETA, RQ, CHAR32))

assert len(CODE) == 35 and len(set(CODE.values())) == 35
assert all(bin(c).count("1") == 4 for c in CODE.values())


def is_valid(code: int) -> bool:
    return bin(code).count("1") == 4


def bits_of(code: int) -> list[int]:
    """Bits in transmission order."""
    return [(code >> i) & 1 for i in range(7)]


def text_to_codes(text: str) -> list[int]:
    """Encode text (upper-cased) with LTRS/FIGS shifts; starts with LTRS.

    Characters with no code are sent as a space. "\\n" is sent as CR LF.
    """
    out = [LTRS]
    shift = "L"
    for ch in text.upper().replace("\r\n", "\n"):
        if ch == "\n":
            out += [CR, LF]
            continue
        if ch in " \r":
            out.append(CODE_OF_LETTER[ch])
            continue
        if ch in CODE_OF_LETTER:
            if shift != "L":
                out.append(LTRS)
                shift = "L"
            out.append(CODE_OF_LETTER[ch])
        elif ch in CODE_OF_FIGURE:
            if shift != "F":
                out.append(FIGS)
                shift = "F"
            out.append(CODE_OF_FIGURE[ch])
        else:
            out.append(SPACE)
    return out


# After an error, a word is only read in figures if it looks like a number
# (digits with . , : / - between groups). Anything else means the shift
# state is probably wrong and the word is read in letters.
_NUMBER_RE = re.compile(r"^\d+([.,:/\-]\d+)*[.,]?$")
_SEPARATORS = frozenset((SPACE, CR, LF))


def codes_to_text(codes: list[int | None], shift: str = "L") -> str:
    """Decode codes (None = error) to text, tracking LTRS/FIGS.

    After an error the shift state is uncertain until the next shift code. In
    that state a word in figures must look like a number; otherwise it and
    what follows are read in letters. Errors become `*`. Control and idle codes produce nothing.
    """
    out: list[str] = []
    uncertain = False
    word: list[int | None] = []

    def flush_word() -> None:
        nonlocal shift
        if not word:
            return
        if uncertain and shift == "F":
            figs = "".join(FIGURE_OF.get(c, "") for c in word if c is not None)
            if not _NUMBER_RE.match(figs):
                shift = "L"
        table = LETTER_OF if shift == "L" else FIGURE_OF
        for c in word:
            out.append("*" if c is None else table.get(c, ""))
        word.clear()

    for c in codes:
        if c is None:
            word.append(None)
            uncertain = True
        elif c == LTRS or c == FIGS:
            flush_word()
            shift = "L" if c == LTRS else "F"
            uncertain = False
        elif c in _SEPARATORS:
            flush_word()
            out.append(LETTER_OF[c])
        elif c in CONTROL:
            continue
        else:
            word.append(c)
    flush_word()
    return "".join(out).replace("\a", "")


def normalize_text(text: str) -> str:
    """Line ends to \\n, trailing spaces trimmed, at most one blank line."""
    t = text.replace("\r\n", "\n").replace("\n\r", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in t.split("\n")]
    res: list[str] = []
    blank = 0
    for ln in lines:
        if ln == "":
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        res.append(ln)
    return "\n".join(res).strip("\n")
