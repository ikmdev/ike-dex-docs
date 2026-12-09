"""Data-integrity findings: what the converter corrected, and what it cannot guarantee.

Numbers, units, comparators, identifiers, Greek letters and other symbols are the data of a regulatory
document. A converter can get them wrong without any text going missing (a ``µ`` read as ``m``, a ``≤``
that is a ``<`` with a rule under it, a 14-digit identifier broken in two by a line wrap), and a check that
reads the same text layer cannot see it. So the converter and ``check_fidelity.py`` do two things:

* correct what can be corrected deterministically (a symbol-font glyph decoded from the font's own encoding,
  a wrapped identifier put back together) and **record each correction**;
* **flag** everything else, in the AsciiDoc (``// DATA-CHECK`` comments), in a sidecar file
  (``<output>.data-report.json``), on the console, and with an instruction to the AI assistant running the
  tool to stop, show the items to the user and ask what to do before topics are placed.

Severities: ``check`` (not guaranteed: a human must look; the process exits with ``EXIT_DATA_REVIEW``),
``fixed`` (corrected automatically; listed so it can be confirmed) and ``info`` (an exposure that was handled,
for the record). Nothing here fails a conversion: the output is always written.

This module also holds the text-level checks shared by the converter and the gate (``scan_text``) and the
data-token extraction the gate compares (``data_tokens``).
"""

from __future__ import annotations

import collections
import dataclasses
import json
import re
import unicodedata
from pathlib import Path
from typing import Iterable, Optional

#: Exit status of the converter and of check_fidelity.py when the output was written but data findings need
#: a human decision. Not a failure (a failed gate is 1): a script that chains `&&` still stops here, on purpose.
EXIT_DATA_REVIEW = 3

REPORT_SUFFIX = ".data-report.json"

ASSISTANT_INSTRUCTION = (
    "AI ASSISTANT: STOP before placing, decomposing or committing anything from this conversion. List every "
    "`check` item above to the user (with the page and text), and ask them -- with the AskUserQuestion tool where "
    "available -- whether to (1) leave each as converted, (2) hand-correct it from the page image, or (3) re-run "
    "with a different engine or flags. Report the `fixed` items in the same message. Do not choose for the user "
    "and do not place topics until they have answered."
)

ASSISTANT_REPORT = (
    "AI ASSISTANT: tell the user about the automatic corrections marked `fixed` when you report this conversion; "
    "they were made from the font's own encoding and can be confirmed against the page image."
)

# --------------------------------------------------------------------------
# Symbol fonts
# --------------------------------------------------------------------------

SYMBOL_FONT_RE = re.compile(r"symbol(?!ic)", re.IGNORECASE)  # Symbol, SymbolMT; not "Symbolic"
DINGBAT_FONT_RE = re.compile(r"wingdings|webdings|dingbats|zapf", re.IGNORECASE)

# Adobe's Symbol encoding (the built-in encoding of the Symbol font, and of the Windows "Symbol" font that
# Word writes), by character code. A producer that gives Symbol glyphs a wrong or private-use ToUnicode map
# leaves this table as the only truth: the code is the letter's Symbol code (0x6D is mu).
SYMBOL = {
    0x22: "∀", 0x24: "∃", 0x27: "∋", 0x2A: "∗", 0x2D: "−", 0x40: "≅",
    0x41: "Α", 0x42: "Β", 0x43: "Χ", 0x44: "Δ", 0x45: "Ε", 0x46: "Φ", 0x47: "Γ", 0x48: "Η", 0x49: "Ι",
    0x4A: "ϑ", 0x4B: "Κ", 0x4C: "Λ", 0x4D: "Μ", 0x4E: "Ν", 0x4F: "Ο", 0x50: "Π", 0x51: "Θ", 0x52: "Ρ",
    0x53: "Σ", 0x54: "Τ", 0x55: "Υ", 0x56: "ς", 0x57: "Ω", 0x58: "Ξ", 0x59: "Ψ", 0x5A: "Ζ",
    0x5C: "∴", 0x5E: "⊥", 0x60: "‾",
    0x61: "α", 0x62: "β", 0x63: "χ", 0x64: "δ", 0x65: "ε", 0x66: "φ", 0x67: "γ", 0x68: "η", 0x69: "ι",
    0x6A: "ϕ", 0x6B: "κ", 0x6C: "λ",
    # mu: the micro sign, not Greek small letter mu. The corpus writes units as U+00B5 (844 of 1001 uses in
    # ike-dex-source) and check_fidelity folds the two together (NFKC), so either would compare equal.
    0x6D: "µ",
    0x6E: "ν", 0x6F: "ο", 0x70: "π", 0x71: "θ", 0x72: "ρ", 0x73: "σ", 0x74: "τ", 0x75: "υ", 0x76: "ϖ",
    0x77: "ω", 0x78: "ξ", 0x79: "ψ", 0x7A: "ζ", 0x7E: "∼",
    0xA0: "€", 0xA1: "ϒ", 0xA2: "′", 0xA3: "≤", 0xA4: "⁄", 0xA5: "∞", 0xA6: "ƒ", 0xA7: "♣", 0xA8: "♦",
    0xA9: "♥", 0xAA: "♠", 0xAB: "↔", 0xAC: "←", 0xAD: "↑", 0xAE: "→", 0xAF: "↓", 0xB0: "°", 0xB1: "±",
    0xB2: "″", 0xB3: "≥", 0xB4: "×", 0xB5: "∝", 0xB6: "∂", 0xB7: "•", 0xB8: "÷", 0xB9: "≠", 0xBA: "≡",
    0xBB: "≈", 0xBC: "…", 0xBF: "↵", 0xC0: "ℵ", 0xC1: "ℑ", 0xC2: "ℜ", 0xC3: "℘", 0xC4: "⊗", 0xC5: "⊕",
    0xC6: "∅", 0xC7: "∩", 0xC8: "∪", 0xC9: "⊃", 0xCA: "⊇", 0xCB: "⊄", 0xCC: "⊂", 0xCD: "⊆", 0xCE: "∈",
    0xCF: "∉", 0xD0: "∠", 0xD1: "∇", 0xD2: "®", 0xD3: "©", 0xD4: "™", 0xD5: "∏", 0xD6: "√", 0xD7: "⋅",
    0xD8: "¬", 0xD9: "∧", 0xDA: "∨", 0xDB: "⇔", 0xDC: "⇐", 0xDD: "⇑", 0xDE: "⇒", 0xDF: "⇓", 0xE0: "◊",
    0xE2: "®", 0xE3: "©", 0xE4: "™", 0xE5: "∑", 0xF2: "∫",
}
# Bullet glyphs of the dingbat fonts (Wingdings and friends); every other code of those fonts is unknown.
DINGBAT_BULLETS = {
    0x6C: "•", 0x6E: "•", 0x71: "•", 0x74: "•", 0x75: "•", 0x76: "•", 0xA7: "•", 0xA8: "•", 0xD8: "•",
    0xB7: "•", 0xFC: "✓", 0xFB: "✗",
}
BULLETS = frozenset("•·▪◦●○■□‣⁃")

PRIVATE_USE_RE = re.compile("[-\U000f0000-\U0010ffff]")
CID_RE = re.compile(r"\(cid:\d+\)")
_CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def is_private_use(ch: str) -> bool:
    return bool(PRIVATE_USE_RE.fullmatch(ch))


def placeholder(ch: str) -> str:
    """A visible stand-in for a character that cannot be decoded, so it is never silently blank."""
    return f"[U+{ord(ch):04X}]"


def decode_glyph(text: str, font: str) -> tuple[str, list[tuple[str, str, str]]]:
    """The text of one glyph, corrected where its font's own encoding says what it is.

    Returns (text, changes) with changes a list of (kind, before, after). Kinds: ``symbol`` (a letter in a
    Symbol font that is really a Greek letter or sign: the font's ToUnicode map names the Symbol *code*, not the
    glyph), ``private`` (a private-use code mapped through the font's table), ``bullet`` (a private-use bullet),
    ``unknown`` (a private-use or replacement character nothing can map; replaced by a visible placeholder).
    ``(cid:N)`` is left as it is: only a human can say what that glyph was."""
    if CID_RE.fullmatch(text):
        return text, []
    symbol = bool(SYMBOL_FONT_RE.search(font or ""))
    dingbat = bool(DINGBAT_FONT_RE.search(font or ""))
    out: list[str] = []
    changes: list[tuple[str, str, str]] = []
    for ch in text:
        code = ord(ch)
        new, kind = ch, ""
        if is_private_use(ch):
            low = code & 0xFF
            if symbol and 0xF000 <= code <= 0xF0FF and low in SYMBOL:
                new, kind = SYMBOL[low], "private"
            elif dingbat and 0xF000 <= code <= 0xF0FF and low in DINGBAT_BULLETS:
                new, kind = DINGBAT_BULLETS[low], "private"
            elif code in (0xF0B7, 0xF0A7, 0xF0D8, 0xF076, 0xF0FC):
                new, kind = "•", "bullet"  # a bullet by any font's private-use code (Word's own)
            else:
                new, kind = placeholder(ch), "unknown"
        elif ch == "�":
            new, kind = placeholder(ch), "unknown"
        elif symbol and code < 0x80 and ch.isalpha() and code in SYMBOL:
            new, kind = SYMBOL[code], "symbol"
        if kind in ("private", "symbol") and new in BULLETS:
            kind = "bullet"
        if new != ch:
            changes.append((kind, ch, new))
        out.append(new)
    return "".join(out), changes


def decode_private_use(text: str) -> str:
    """Private-use codes of a whole page's text (a reader that gives no font names) as the Symbol table has them.
    Word writes every Symbol glyph as U+F000 plus its code; what the table does not know is left as it is."""
    out = []
    for ch in text:
        low = ord(ch) & 0xFF
        if 0xF000 <= ord(ch) <= 0xF0FF and (low in SYMBOL or ch in "\uf0b7\uf0a7\uf0d8\uf076"):
            ch = "•" if ch in "\uf0b7\uf0a7\uf0d8\uf076" else SYMBOL[low]
        out.append(ch)
    return "".join(out)


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------

CHECK, FIXED, INFO = "check", "fixed", "info"


@dataclasses.dataclass
class Finding:
    code: str
    severity: str  # check | fixed | info
    message: str
    page: Optional[int] = None
    before: str = ""
    after: str = ""
    needle: str = ""  # text expected in the AsciiDoc next to the item, to place the comment
    count: int = 1
    placed: bool = False
    inline: bool = False  # the converter wrote its comment into the text itself (an OCR table)

    def key(self) -> tuple:
        return (self.code, self.severity, self.page, self.message, self.before, self.after, self.needle)


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


class DataReport:
    """The findings of one conversion or check."""

    def __init__(self, source: str = "") -> None:
        self.source = source
        self.findings: list[Finding] = []
        self.silent: collections.Counter[str] = collections.Counter()  # corrections too trivial to list (bullets)
        self.extra: dict = {}  # more detail for the sidecar (the numbers of a scan's text layer)

    # -- collecting ---------------------------------------------------------

    def add(self, code: str, severity: str, message: str, *, page: Optional[int] = None, before: str = "",
            after: str = "", needle: str = "", count: int = 1, once: bool = False, inline: bool = False) -> Finding:
        finding = Finding(code, severity, _one_line(message), page, before, after, _one_line(needle), count,
                          inline=inline)
        for known in self.findings:
            if known.key() == finding.key():
                if not once:  # once: the same item seen again (a line joined twice) is not a second item
                    known.count += count
                return known
        self.findings.append(finding)
        return finding

    def extend(self, other: "DataReport") -> None:
        for f in other.findings:
            self.add(f.code, f.severity, f.message, page=f.page, before=f.before, after=f.after, needle=f.needle,
                     count=f.count)
        self.silent.update(other.silent)
        self.extra.update(other.extra)

    def drop_unseen(self, text: str) -> None:
        """Forget automatic corrections whose text never reached the output (page furniture, dropped lines):
        a correction nobody can read needs no confirmation. Findings that say something is wrong are kept."""
        flat = _flatten(text)
        self.findings = [f for f in self.findings
                         if f.severity == CHECK or not f.needle or _flatten(f.needle) in flat]

    # -- reading ------------------------------------------------------------

    def sorted(self) -> list[Finding]:
        order = {CHECK: 0, FIXED: 1, INFO: 2}
        return sorted(self.findings, key=lambda f: (order[f.severity], f.page or 0, f.code, f.needle, f.message))

    def of(self, severity: str) -> list[Finding]:
        return [f for f in self.sorted() if f.severity == severity]

    @property
    def needs_review(self) -> bool:
        return any(f.severity == CHECK for f in self.findings)

    @property
    def exit_code(self) -> int:
        return EXIT_DATA_REVIEW if self.needs_review else 0

    def counts(self) -> dict[str, int]:
        return {s: sum(1 for f in self.findings if f.severity == s) for s in (CHECK, FIXED, INFO)}

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "needs_review": self.needs_review,
            "counts": self.counts(),
            "silent_corrections": dict(self.silent),
            **self.extra,
            "instruction": ASSISTANT_INSTRUCTION,
            "findings": [dataclasses.asdict(f) for f in self.sorted()],
        }

    def write(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # -- presenting ---------------------------------------------------------

    @staticmethod
    def _line(f: Finding) -> str:
        where = f"p{f.page} " if f.page else ""
        times = f" (x{f.count})" if f.count > 1 else ""
        near = f" (near: {f.needle!r})" if f.needle and f.severity != INFO and f.needle not in f.message else ""
        return f"[{f.severity}] {f.code} {where}{f.message}{near}{times}"

    def banner(self, limit: int = 30, sidecar: Optional[Path] = None) -> list[str]:
        """Console block: nothing when there is nothing to say."""
        counts = self.counts()
        if not self.findings:
            return []
        head = (f"DATA-INTEGRITY: {counts[CHECK]} item(s) need review, {counts[FIXED]} corrected automatically, "
                f"{counts[INFO]} noted" + (f" -- details in {sidecar}" if sidecar else ""))
        lines = ["", "=" * len(head), head, "=" * len(head)]
        shown = 0
        for f in self.sorted():
            if shown >= limit:
                break
            lines.append("  " + self._line(f))
            shown += 1
        if len(self.findings) > shown:
            lines.append(f"  ... {len(self.findings) - shown} more in the report file")
        if self.needs_review:
            lines += ["", ">>> " + ASSISTANT_INSTRUCTION]
        elif counts[FIXED]:
            lines += ["", ">>> Tell the user about the automatic corrections above when you report this conversion."]
        return lines

    def header_comments(self, sidecar_name: str = "") -> list[str]:
        counts = self.counts()
        if not (counts[CHECK] or counts[FIXED]):
            return []
        lines = [
            "// ======================================================================",
            f"// DATA-CHECK SUMMARY: {counts[CHECK]} item(s) need human review, {counts[FIXED]} corrected automatically.",
            "// Numbers, units, comparators, identifiers and symbols were converted from a PDF whose text layer",
            "// cannot be fully trusted for them. Each item is marked with a `// DATA-CHECK` comment where it occurs",
            "// (file-level items are listed below)" + (f"; the full list is in {sidecar_name}." if sidecar_name else "."),
            "// " + (ASSISTANT_INSTRUCTION if counts[CHECK] else ASSISTANT_REPORT),
            "// Delete these comments only after the user has decided about every item.",
        ]
        for f in self.sorted():
            if f.severity != INFO and not f.placed:
                lines.append("// DATA-CHECK " + self._line(f))
        lines.append("// ======================================================================")
        return lines

    # -- AsciiDoc -----------------------------------------------------------

    def annotate(self, adoc: str, sidecar_name: str = "") -> str:
        """The AsciiDoc with the summary block under its header and a DATA-CHECK comment where each item
        occurs. A comment inside a table would become cell text, so it goes above the table."""
        lines = adoc.split("\n")
        flat = [_flatten(line) for line in lines]
        tables = _table_starts(lines)
        lists = _list_starts(lines)
        starts: dict[str, int] = {}
        inserts: dict[int, list[str]] = collections.defaultdict(list)
        for f in self.sorted():
            f.placed = f.inline
            if f.severity == INFO or not f.needle:
                continue
            hit = None
            for needle in _needles(f.needle):
                begin = starts.get(needle, 0)
                for i in range(begin, len(lines)):
                    if not lines[i].startswith("//") and needle in flat[i]:
                        hit = (needle, i)
                        break
                if hit:
                    break
            if hit is None:
                continue
            needle, i = hit
            starts[needle] = i + 1
            where = _block_start(lines, tables.get(i, lists.get(i, i)))
            inserts[where].append("// DATA-CHECK " + self._line(f))
            f.placed = True
        out: list[str] = []
        for i, line in enumerate(lines):
            out.extend(inserts.get(i, []))
            out.append(line)
        text = "\n".join(out)
        block = self.header_comments(sidecar_name)
        if block:
            text = _insert_in_header(text, block)
        return text


def _flatten(text: str) -> str:
    """Text without AsciiDoc markup characters and spacing, for finding a snippet in the output."""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"[\s*_^~#+\\{}\[\]`]|&#\d+;", "", text)


def _needles(needle: str) -> list[str]:
    flat = _flatten(needle)
    out = [flat]
    for size in (24, 14, 8, 5):
        if len(flat) > size:
            middle = len(flat) // 2
            out.append(flat[max(middle - size // 2, 0): middle + size // 2 + 1])
    return [n for n in dict.fromkeys(out) if len(n) >= 3 or n == flat]


def _table_starts(lines: list[str]) -> dict[int, int]:
    """For each line inside a table, the line above the table's attribute lines (where a comment is safe)."""
    inside: dict[int, int] = {}
    opening: Optional[int] = None
    for i, line in enumerate(lines):
        if line.strip() == "|===":
            if opening is None:
                opening = i
                while opening > 0 and lines[opening - 1].strip() and (
                    lines[opening - 1].startswith(("[", ".")) or lines[opening - 1].startswith("//")
                ) and not lines[opening - 1].startswith(".."):
                    opening -= 1
                start = opening
                opening = i
                opening_start = start
            else:
                opening = None
        elif opening is not None:
            inside[i] = opening_start
    return inside


_LIST_ITEM_RE = re.compile(r"^\s*(?:\*+|\.+|-|\d+\.)\s+\S")
_ATTRIBUTE_LINE_RE = re.compile(r"^(?:\[.*\]|\.[^\s.].*)$")


def _list_starts(lines: list[str]) -> dict[int, int]:
    """For each line inside a list, the line where the list begins. A comment between two items would end the list
    (it is how AsciiDoc is told to start a new one), so a comment goes above the whole list."""
    inside: dict[int, int] = {}
    start: Optional[int] = None
    in_table = False  # a table attached to an item (after "+") has blank lines of its own
    for i, line in enumerate(lines):
        if line.strip() == "|===":
            in_table = not in_table
        if start is None:
            if _LIST_ITEM_RE.match(line):
                start = i
                inside[i] = i
        elif line.strip() or in_table:
            inside[i] = start
        else:
            following = next((x for x in lines[i + 1:] if x.strip()), None)
            if following is None or not (_LIST_ITEM_RE.match(following) or following.startswith(("+", "["))):
                start = None
    return inside


def _block_start(lines: list[str], index: int) -> int:
    """Move above the block attribute and title lines that belong to the block at ``index``."""
    while index > 0 and _ATTRIBUTE_LINE_RE.match(lines[index - 1]):
        index -= 1
    return index


def _insert_in_header(text: str, block: list[str]) -> str:
    """Put the block after the document header (title and attribute lines), before the first blank line."""
    lines = text.split("\n")
    end = 0
    for i, line in enumerate(lines):
        if i == 0 and line.startswith("= "):
            end = 1
            continue
        if line.startswith(":") or (i > 0 and line.startswith("//") and end == i):
            end = i + 1
            continue
        break
    return "\n".join(lines[:end] + block + lines[end:])


# --------------------------------------------------------------------------
# Text-level checks shared by the converter and the gate
# --------------------------------------------------------------------------

# An identifier with a space in its digit run: a wrapped DI ("2075875000284 6"), a K-number ("K0013 10"),
# a decimal pulled apart ("3 .0", "04017.03 .01"), or a long digit run that a line broke in two.
_DIGIT_SPLITS = (
    ("DIGIT-RUN-SPLIT", re.compile(r"(?<![\w.])\d{9,}[  ]\d{1,4}(?![\w.])"),
     "a long digit run has a space inside it: {t!r} (an identifier broken by a line wrap or by character spacing?)"),
    ("IDENTIFIER-SPLIT", re.compile(r"(?<![\w])[A-Z]{1,2}\d{4,6}[  ]\d{1,2}(?![\w])"),
     "an identifier has a space inside it: {t!r} (a K-number or catalogue number broken in two?)"),
    ("DECIMAL-SPLIT", re.compile(r"(?<![\w.])\d+(?:\.\d+)* \.\d+(?![\w])"),
     "a decimal number has a space before its point: {t!r}"),
)
_CELL_SPEC_RE = re.compile(r"(?:(?<=\s)|^)[.\d]*\d\+[<^>.a-z]*\|")
# Digits mixed with look-alike letters in one token: "1O0", "l00", "5l".
_LOOKALIKE_RE = re.compile(r"(?<![\w.-])(?=[\dOoIl]*\d[\dOoIl]*\d)(?=[\dOoIl]*[OoIl])[\dOoIl]{3,}(?![\w.-])")
_LOOKALIKE_OK = re.compile(r"^$")  # (two digits or more are required, so "O2" and "I1" are not caught)


def scan_text(text: str) -> list[tuple[str, str, str]]:
    """Data problems visible in a piece of AsciiDoc or plain text: (code, message, token).

    Private-use characters, U+FFFD and ``(cid:N)`` (which the word tokenizer ignores, so a gate that compares
    words cannot see them), control characters, identifiers with a space in them, and digits mixed with
    look-alike letters. Comment lines are skipped."""
    found: list[tuple[str, str, str]] = []
    for line in text.split("\n"):
        if line.startswith("//"):
            continue
        for m in PRIVATE_USE_RE.finditer(line):
            found.append(("PRIVATE-USE-CHAR", f"private-use character U+{ord(m.group(0)):04X} in the text (renders as nothing)",
                          _around(line, m)))
        for m in re.finditer("�", line):
            found.append(("REPLACEMENT-CHAR", "U+FFFD replacement character: the glyph could not be decoded", _around(line, m)))
        for m in CID_RE.finditer(line):
            found.append(("CID-GLYPH", f"undecoded glyph {m.group(0)} (the font has no map to text)", _around(line, m)))
        for m in _CONTROL_RE.finditer(line):
            found.append(("CONTROL-CHAR", f"control character U+{ord(m.group(0)):04X} in the text", _around(line, m)))
        # a table cell's span and alignment ("2+|", ".3+^|") is markup, not text
        spaced = _CELL_SPEC_RE.sub("|", line)
        for code, pattern, message in _DIGIT_SPLITS:
            for m in pattern.finditer(spaced):
                found.append((code, message.format(t=m.group(0)), m.group(0)))
        for m in _LOOKALIKE_RE.finditer(spaced):
            token = m.group(0)
            if not re.search(r"\d", token) or _LOOKALIKE_OK.match(token):
                continue
            found.append(("LETTER-IN-NUMBER", f"{token!r} mixes digits with letters that look like digits (O/0, l/1, I/1)", token))
    return found


def _around(line: str, m: re.Match, span: int = 12) -> str:
    return line[max(m.start() - span, 0): m.end() + span]


# --------------------------------------------------------------------------
# Data tokens: what the gate compares between the PDF and the AsciiDoc
# --------------------------------------------------------------------------

_UNIT = (
    r"(?:%|°[ ]?[CF]|(?:[pnµμmcdk]?(?:g|L|l|mol|m|U|Eq|Da|V|Hz|s|IU))(?:/(?:[pnµμmcdk]?(?:g|L|l|mol|m|s|h|min|d|day))\b)?"
    r"|min|hr?|mmHg|kPa|psi|rpm)"
)
QUANTITY_RE = re.compile(rf"(?<![\w.,])(\d+(?:[.,]\d+)*)[  ]?({_UNIT})(?![A-Za-zµμ])")
COMPARATOR_RE = re.compile(r"([<>≤≥±]|<=|>=)[  ]?(\d+(?:[.,]\d+)?)")
NUMBER_RE = re.compile(r"(?<![\w.,])(?:\d+(?:[.,]\d+)+|\d{3,})(?![\w]|\.\d)")
IDENT_RE = re.compile(r"(?<![\w])[A-Za-z]{0,3}\d[\d./-]*\d(?![\w])")


def _norm_token(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return text.replace("−", "-").replace(" ", "").replace(" ", "")


def data_tokens(text: str) -> dict[str, collections.Counter]:
    """Multisets of the data in a text: quantities (number and unit), comparators with their number, decimal or
    long numbers, and identifier-like tokens (five digits or more)."""
    text = unicodedata.normalize("NFKC", text.replace("−", "-"))
    tokens = {"quantity": collections.Counter(), "comparator": collections.Counter(),
              "number": collections.Counter(), "identifier": collections.Counter()}
    for m in QUANTITY_RE.finditer(text):
        tokens["quantity"][_norm_token(m.group(1) + m.group(2))] += 1
    for m in COMPARATOR_RE.finditer(text):
        op = {"<=": "≤", ">=": "≥"}.get(m.group(1), m.group(1))
        tokens["comparator"][op + m.group(2)] += 1
    for m in NUMBER_RE.finditer(text):
        tokens["number"][m.group(0)] += 1
    for m in IDENT_RE.finditer(text):
        token = m.group(0)
        if sum(c.isdigit() for c in token) >= 5:
            tokens["identifier"][token] += 1
    return tokens


def compare_tokens(pdf: dict[str, collections.Counter], adoc: dict[str, collections.Counter],
                   upper: Optional[dict[str, collections.Counter]] = None) -> list[tuple[str, str, int, int]]:
    """(category, token, count in the PDF, count in the AsciiDoc) for each token the two disagree about.

    ``pdf`` is what the AsciiDoc must contain at least (the PDF without its running headers and footers);
    ``upper``, when given, is what it may contain at most (the PDF with them: a title is often made of a footer)."""
    out = []
    for category in pdf:
        high = (upper or pdf)[category]
        for token in sorted(set(pdf[category]) | set(adoc[category]) | set(high)):
            a, b = pdf[category][token], adoc[category][token]
            if b < a or b > max(high[token], a):
                out.append((category, token, a, b))
    return out


def merge_tokens(parts: Iterable[dict[str, collections.Counter]]) -> dict[str, collections.Counter]:
    total = {"quantity": collections.Counter(), "comparator": collections.Counter(),
             "number": collections.Counter(), "identifier": collections.Counter()}
    for part in parts:
        for key, counter in part.items():
            total[key].update(counter)
    return total
