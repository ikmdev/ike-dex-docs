"""Check how faithfully an AsciiDoc file represents the PDF it was converted from.

Usage:

    python check_fidelity.py source.pdf output.adoc
    python check_fidelity.py source.pdf output.adoc --rendered rendered.pdf --diff-dir work/diff
    python check_fidelity.py source.pdf output.adoc --json report.json

The AsciiDoc is parsed with Pandoc (its AsciiDoc reader understands tables with
row and column spans, lists and inline emphasis) and compared with the PDF on:

* Text: every word of the PDF (minus running headers and footers) should appear, in order,
  in the AsciiDoc. A tagged PDF supplies its words in tag order, without untagged text and
  contents lists; an untagged one uses the text layer. Reported per page.
* Tables: the PDF's tag structure (Word and Acrobat export one for accessible
  PDFs) lists each logical table with its rows and cells. Each must be matched
  by AsciiDoc table(s) with the same cell text and the same cells per row. An
  untagged PDF has no tags, so its tables are the ones drawn with ruling lines;
  the check is skipped, with a notice, when it has none.
* Lists and headings: item counts, and whether heading levels were flattened.
* Emphasis: italic and bold words in the PDF versus emphasised words in the
  AsciiDoc.
* Links, pictures, captions and callouts: each counted in the PDF with code of its own, not the
  converter's, and in the AsciiDoc. A web or mail link annotation should be a link; a picture or a
  drawing should be a picture (or an OCR table), and the picture file should have something in it;
  a "Table 6." line should be a block title; a bold "Note" or "Important" label should be an
  admonition. A shortfall is a warning, except a missing link or a blank picture, which fails.
* Appearance (optional): with ``--rendered``, a PDF built from the AsciiDoc is
  compared page by page with the source. Pagination rarely matches exactly, so
  treat the score as a guide; ``--diff-dir`` writes side-by-side images.

* Data integrity (see data_integrity.py): numbers, units, comparators and identifiers of the PDF, read from its
  characters, must be the same multisets as the AsciiDoc's, with no tolerance; private-use characters, U+FFFD and
  ``(cid:N)`` in the AsciiDoc, symbol and map-less fonts, signs the author underlined, and invisible (OCR) text are
  listed. These findings are not failures: they are the places where a person must decide, and the report ends
  with an instruction to an AI assistant to stop and ask the user before placing topics.

The exit status is 1 when a gate fails, so the check can guard a conversion; it is 3 (``EXIT_DATA_REVIEW``) when
every gate passes but data findings need a human decision.
Tag structure carries no cell span attributes in the PDFs seen so far, so a
table's spans are checked indirectly, through its cells per row.
"""

from __future__ import annotations

import argparse
import collections
import difflib
import html.parser
import statistics
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Optional

import pdf_char_traits  # noqa: F401  (pdfplumber then reports clip, render mode, glyph code and character spacing)
from data_integrity import (
    CHECK, CID_RE, EXIT_DATA_REVIEW, FIXED, INFO, REPORT_SUFFIX, DataReport, compare_tokens, data_tokens,
    decode_glyph, decode_private_use, merge_tokens, scan_text,
)
from structure_pages import paged_structure_tree

_TOKEN_RE = re.compile(r"[^\W_]+|[%±≥≤<>=×°+/]")
_ITALIC_RE = re.compile(r"italic|oblique", re.IGNORECASE)
_BOLD_RE = re.compile(r"bold|black|heavy", re.IGNORECASE)


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------


def normalize(text: str) -> str:
    """NFKC-fold, make soft/odd hyphens ordinary, and lowercase."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("￾", "-").replace("­", "-")
    return text.lower()


def tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(normalize(text))


def cell_key(text: str) -> str:
    """Whitespace- and punctuation-insensitive form of a table cell."""
    return "".join(_TOKEN_RE.findall(normalize(text)))


def _roman(number: int) -> str:
    out = ""
    for value, numeral in ((10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= value:
            out += numeral
            number -= value
    return out


def _list_marker(style: str, number: int) -> str:
    if style == "LowerAlpha":
        return chr(ord("a") + (number - 1) % 26)
    if style == "UpperAlpha":
        return chr(ord("A") + (number - 1) % 26)
    if style == "LowerRoman":
        return _roman(number)
    if style == "UpperRoman":
        return _roman(number).upper()
    return str(number)


# --------------------------------------------------------------------------
# AsciiDoc model (via Pandoc's JSON AST)
# --------------------------------------------------------------------------


_CAPTIONED_RE = re.compile(r'^\[(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION),caption="([^"]+)"\]\n(====\n)?', re.MULTILINE)


def _with_labels(text: str) -> str:
    """An admonition's ``caption="Notice"`` is the label it is shown under: Pandoc does not read it, so
    the label is written into the first paragraph, where it stands in the PDF."""
    return _CAPTIONED_RE.sub(lambda m: f"[NOTE]\n{m.group(2) or ''}{m.group(1)}: ", text)


class AsciiDocModel:
    """Text, headings, lists, tables and emphasis read from an AsciiDoc file."""

    def __init__(self, path: Path) -> None:
        import pypandoc

        text = _with_labels(path.read_text(encoding="utf-8"))
        ast = json.loads(pypandoc.convert_text(text, "json", format="asciidoc"))
        self.words: list[str] = []
        self.texts: list[str] = []  # the text of each paragraph, heading and table cell, spaces kept
        self.heading_levels: list[int] = []
        self.list_items = 0
        self.tables: list[dict[str, Any]] = []
        self.emphasis_words = {"italic": 0, "bold": 0, "underline": 0, "super": 0}
        self.links: list[str] = []
        self.image_urls: list[str] = []
        self.table_ranges: list[tuple[int, int]] = []  # word index ranges that came from tables
        # the document title (= Title) is metadata to Pandoc, not a block
        title = ast.get("meta", {}).get("title", {})
        self.title_text = ""
        if title.get("t") == "MetaInlines":
            self.title_text = self._text(title["c"])
            self._emit(self.title_text)
        elif title.get("t") == "MetaString":
            self.title_text = title["c"]
            self._emit(title["c"])
        self._blocks(ast["blocks"])
        # a table written with no frame or grid is a list set in aligned columns, not a ruled table of the PDF:
        # its words are text in the PDF's reading order
        flags, inside, previous = [], False, ""
        for line in text.split("\n"):
            if line == "|===":
                if not inside:
                    flags.append("frame=none" in previous and "grid=none" in previous)
                inside = not inside
            previous = line
        self.unruled = {i for i, flag in enumerate(flags) if flag} if len(flags) == len(self.tables) else set()

    @property
    def words_outside_tables(self) -> list[str]:
        inside = {i for n, (a, b) in enumerate(self.table_ranges) if n not in self.unruled for i in range(a, b)}
        return [w for i, w in enumerate(self.words) if i not in inside]

    # -- inlines -----------------------------------------------------------

    def _inlines(self, items: Iterable[dict], sink: list[str]) -> None:
        for item in items:
            kind, content = item["t"], item.get("c")
            if kind == "Str":
                sink.append(content)
            elif kind in ("Space", "SoftBreak", "LineBreak"):
                sink.append(" ")
            elif kind == "Code":
                sink.append(content[1])
            elif kind in ("Emph", "Strong", "Underline"):
                before = len(sink)
                self._inlines(content, sink)
                key = {"Emph": "italic", "Strong": "bold", "Underline": "underline"}[kind]
                self.emphasis_words[key] += len(tokens("".join(sink[before:])))
            elif kind in ("Superscript", "Subscript"):
                self.emphasis_words["super"] += kind == "Superscript"
                self._inlines(content, sink)
            elif kind in ("Strikeout", "SmallCaps"):
                self._inlines(content, sink)
            elif kind in ("Quoted",):
                self._inlines(content[1], sink)
            elif kind in ("Span",):
                self._inlines(content[1], sink)
            elif kind == "Link":
                self.links.append(content[2][0])
                self._inlines(content[1], sink)
            elif kind in ("Cite",):
                self._inlines(content[1], sink)
            elif kind == "Image":
                self.image_urls.append(content[2][0])
                # A picture's description holds the text drawn on it, which the PDF's text layer counts.
                alt = self._text(content[1])
                marker = "Text in the picture:"
                if marker in alt:
                    sink.append(alt.split(marker, 1)[1])
            # Note, Math, RawInline: nothing comparable.

    def _text(self, items: Iterable[dict]) -> str:
        sink: list[str] = []
        self._inlines(items, sink)
        return "".join(sink)

    # -- blocks ------------------------------------------------------------

    def _emit(self, text: str) -> None:
        self.texts.append(text)
        self.words.extend(tokens(text))

    def _blocks(self, blocks: Iterable[dict]) -> None:
        for block in blocks:
            kind, content = block["t"], block.get("c")
            if kind == "Header":
                self.heading_levels.append(content[0])
                heading = self._text(content[2])
                self._emit(heading)
                self.emphasis_words["bold"] += len(tokens(heading))  # headings are set in bold
            elif kind in ("Para", "Plain"):
                self._emit(self._text(content))
            elif kind == "LineBlock":
                for line in content:
                    self._emit(self._text(line))
            elif kind in ("CodeBlock", "RawBlock"):
                self._emit(content[1])
            elif kind == "BlockQuote":
                self._blocks(content)
            elif kind == "Div":
                self._blocks(content[1])
            elif kind == "BulletList":
                for item in content:
                    self.list_items += 1
                    self._blocks(item)
            elif kind == "OrderedList":
                (start, style, _delim), items = content
                number = start
                style = style["t"]
                for item in items:
                    self.list_items += 1
                    self._emit(_list_marker(style, number))
                    number += 1
                    self._blocks(item)
            elif kind == "DefinitionList":
                for term, definitions in content:
                    self.list_items += 1
                    self._emit(self._text(term))
                    for definition in definitions:
                        self._blocks(definition)
            elif kind == "Table":
                self._table(content)
            elif kind == "Figure":
                self._blocks(content[2])
                self._blocks(content[1][1])

    def _table(self, content: list) -> None:
        _attr, caption, colspecs, head, bodies, foot = content
        self._blocks(caption[1])
        table_start = len(self.words)
        rows: list[list[str]] = []
        spans = 0
        raw_rows = list(head[1])
        for body in bodies:
            raw_rows += body[2] + body[3]
        raw_rows += foot[1]
        carried: collections.Counter[int] = collections.Counter()  # columns held by earlier row spans
        for number, row in enumerate(raw_rows):
            cells: list[str] = []
            widths: list[int] = []
            for _cattr, _align, rowspan, colspan, cell_blocks in row[1]:
                spans += rowspan > 1 or colspan > 1
                before = len(self.words)
                self._blocks(cell_blocks)
                cells.append(" ".join(self.words[before:]))
                widths.append(colspan)
                for later in range(number + 1, number + rowspan):
                    carried[later] += colspan
            # Pandoc fills the columns that row spans already cover with empty cells at the end.
            room = len(colspecs) - carried[number]
            while len(cells) > 1 and sum(widths) > room and not cells[-1]:
                cells.pop()
                widths.pop()
            rows.append(cells)
        self.table_ranges.append((table_start, len(self.words)))
        self.tables.append({"rows": rows, "spans": spans, "columns": len(colspecs)})


# --------------------------------------------------------------------------
# PDF model (text layer, tag structure, fonts)
# --------------------------------------------------------------------------


def _same_header(above: list[list[str]], below: list[list[str]]) -> bool:
    """Is ``below`` the header ``above`` repeated? Each of its rows is the row above or the row above with
    cells missing (a producer can tag one cell of a repeated header as part of the row before it)."""
    if len(above) != len(below) or not above:
        return False

    def subsequence(small: list[str], big: list[str]) -> bool:
        it = iter(big)
        return all(any(x == y for y in it) for x in small)

    return all(a == b or (sum(1 for c in b if c) >= 2 and subsequence(b, a)) for a, b in zip(above, below))


def _run_text(chars: list[dict]) -> str:
    """The text of one marked-content run, with a space where the PDF draws a gap or starts a new line.
    Some producers (browsers) draw words without a space character."""
    out: list[str] = []
    before: Optional[dict] = None
    for char in chars:
        size = char.get("size") or 10
        matrix = char.get("matrix") or (1, 0, 0, 1, 0, 0)
        if before is not None and char["text"].strip() and before["text"].strip():
            if abs(matrix[1]) > abs(matrix[0]):  # text on its side: the gap is along the page, the line across it
                gap = (before["top"] - char["bottom"]) if matrix[1] > 0 else (char["top"] - before["bottom"])
                across = abs(char["x0"] - before["x0"])
            else:
                gap, across = char["x0"] - before["x1"], abs(char["top"] - before["top"])
            if gap > 0.18 * size or across > 0.5 * size:
                out.append(" ")
        out.append(char["text"])
        before = char
    return "".join(out)


def _column_major(chars: list[dict]) -> list[dict]:
    """A run that holds the lines of several columns (a producer tags a page of a table as one run) is in
    drawing order, row by row across the columns. Its words belong column by column, as a reader takes them
    and as a converter writes the cells: split where a gutter, no character crosses, runs the height of the
    text, and put the columns left to right."""
    if len(chars) < 80:
        return chars
    visible = [c for c in chars if c["text"].strip()]
    spans = sorted((c["x0"], c["x1"]) for c in visible)
    size = statistics.median((c.get("size") or 10) for c in visible)
    columns: list[list[float]] = [[spans[0][0], spans[0][1]]]
    for x0, x1 in spans[1:]:
        if x0 - columns[-1][1] > 1.5 * size:
            columns.append([x0, x1])
        else:
            columns[-1][1] = max(columns[-1][1], x1)
    if len(columns) < 2:
        return chars
    rows = {round(c["top"] / max(size, 1)) for c in visible}
    if len(rows) < 8:  # a few lines across columns are a row of a table, read across
        return chars

    def column_of(char: dict) -> int:
        middle = (char["x0"] + char["x1"]) / 2
        return next((i for i, (a, b) in enumerate(columns) if a - 0.1 <= middle <= b + 0.1), 0)

    ordered = sorted(chars, key=lambda c: (column_of(c), round(c["top"] / max(size / 2, 1)), c["x0"]))
    return ordered


def _continuation_runs(tree: list[dict]) -> set[tuple[int, int]]:
    """Marked content that carries a table on to a later page outside the cells that began there.

    A producer cuts a cell at a page break and tags what is left on the next page in one of two ways: as a
    Table with no rows of its own, on a page the table above runs into or just past, or as the later-page
    marks of a cell that spans two pages. Either way the tags list the first parts of all the cells on a page,
    and only then the rest of each, while a converter writes each cell whole."""

    def marks(node: dict) -> list[tuple[int, int]]:
        found = list(node.get("mcid_pages") or [])
        for child in node.get("children", []):
            found += marks(child)
        return found

    def has_rows(node: dict) -> bool:
        return any(
            c["type"] == "TR" or (c["type"] in ("THead", "TBody", "TFoot") and any(r["type"] == "TR" for r in c.get("children", [])))
            for c in node.get("children", [])
        )

    tables: list[dict] = []
    cells: list[dict] = []

    def walk(node: dict) -> None:
        if node["type"] == "Table":
            tables.append(node)
        elif node["type"] in ("TD", "TH"):
            cells.append(node)
        for child in node.get("children", []):
            walk(child)

    for root in tree:
        walk(root)
    spans = [(min(p for p, _ in found), max(p for p, _ in found)) for t in tables if has_rows(t) and (found := marks(t))]
    runs: set[tuple[int, int]] = set()
    for table in tables:
        if not has_rows(table):
            runs.update((p, m) for p, m in table.get("mcid_pages") or [] if any(first < p <= last + 1 for first, last in spans))
    for cell in cells:
        found = marks(cell)
        pages = sorted({p for p, _ in found})
        if len(pages) > 1:
            runs.update((p, m) for p, m in found if p > pages[0])
    return runs


def _split_cells(chars: list[dict]) -> list[list[dict]]:
    """Cut a run into the cells it holds: a producer lists one cell's text top to bottom and then the next, so
    the reading position jumping back up the page starts the next cell. Text on its side is one piece."""
    if not all(c.get("upright", True) for c in chars):
        return [chars]
    pieces: list[list[dict]] = []
    before: Optional[float] = None
    for char in chars:
        if before is not None and pieces and char["top"] < before - 6:
            pieces.append([])
        if not pieces:
            pieces.append([])
        pieces[-1].append(char)
        before = char["top"]
    return pieces


def _in_order(words: list[str], reference: list[str]) -> int:
    """How many of ``words`` are found in order in ``reference``."""
    return sum(b.size for b in difflib.SequenceMatcher(None, words, reference, autojunk=False).get_matching_blocks())


class PdfModel:
    """Per-page words, tagged tables and lists, and italic/bold word counts."""

    def __init__(self, path: Path, ignore: list[str]) -> None:
        import pdfplumber
        import pypdfium2 as pdfium

        self.path = path
        pages = pdfium.PdfDocument(str(path))
        raw_pages = [
            re.split(r"\r?\n", decode_private_use(pages[i].get_textpage().get_text_range()))
            for i in range(len(pages))
        ]
        pages.close()
        self.page_count = len(raw_pages)
        self.furniture = self._furniture(raw_pages, ignore)
        self.page_words: list[list[str]] = []
        for lines in raw_pages:
            kept = [ln for i, ln in enumerate(lines) if not self._is_furniture(ln, i, len(lines), self.furniture)]
            self.page_words.append(tokens("\n".join(kept)))

        self.plumber = pdfplumber.open(str(path))
        self.italic_words = 0
        self.bold_words = 0
        self.mcid_text: dict[int, dict[int, str]] = {}
        self.mcid_chars: dict[int, dict[int, list[dict]]] = {}  # the characters of each run, in reading order
        self._bold: list[tuple[int, Optional[int], int, tuple[float, float]]] = []  # page, mcid, words, centre
        self._scan_characters()
        self.tagged = False
        self.image_pages = self._image_pages()
        self.tables: list[dict[str, Any]] = []
        self.repeated_header_words: list[str] = []  # header rows a ruled table repeats on its later pages
        self.tag_repeated_words: list[str] = []  # the same for tagged tables, for a PDF read from its text layer
        self.list_items = 0
        # Words per page in the tag tree's reading order (None for an untagged PDF).
        self.tag_page_words: Optional[list[list[str]]] = None
        # The same words run by run, (page, run, words) in reading order, so a run can be judged on its own.
        self.tag_runs: list[tuple[int, int, list[str]]] = []
        # Runs that carry a table on to a later page outside the cells that began there (see _continuation_runs).
        self.continuations: set[tuple[int, int]] = set()
        self._scan_structure()
        # For an untagged PDF with ruled tables: words in page order, without tables or running headers.
        self.layout_order_words: Optional[list[list[str]]] = None
        if not self.tagged:
            self._scan_ruled_tables()
            if self.tables:
                self._scan_layout_order()

    # -- running headers and footers -----------------------------------------

    @staticmethod
    def _line_key(line: str) -> str:
        """The line with its digits removed, so "Title 5", "6 Title" and "Title" are one running header."""
        text = " ".join(re.sub(r"\d+", " ", normalize(line)).split())
        return text or "#"

    def close(self) -> None:
        self.plumber.close()

    def _is_furniture(self, line: str, index: int, count: int, furniture: set[str]) -> bool:
        """Is this line running furniture? A line of digits only (a page number) counts only within the
        first two or last three lines of a page, so a table cell "25" is not taken for one."""
        key = self._line_key(line)
        return key in furniture and (key != "#" or index < 2 or index >= count - 3)

    def _furniture(self, pages: list[list[str]], ignore: list[str]) -> set[str]:
        """Lines that repeat on most pages once digits are ignored, plus --ignore matches."""
        seen: collections.Counter[str] = collections.Counter()
        for lines in pages:
            seen.update({
                self._line_key(ln) for i, ln in enumerate(lines)
                if ln.strip() and (self._line_key(ln) != "#" or i < 2 or i >= len(lines) - 3)
            })
        threshold = max(3, int(0.6 * len(pages)))
        furniture = {key for key, count in seen.items() if key and count >= threshold}
        patterns = [re.compile(p, re.IGNORECASE) for p in ignore]
        for lines in pages:
            for line in lines:
                if any(p.search(line) for p in patterns):
                    furniture.add(self._line_key(line))
        return furniture

    # -- characters: fonts and marked-content text --------------------------

    def _scan_characters(self) -> None:
        for number, page in enumerate(self.plumber.pages, 1):
            runs: dict[int, list[dict]] = collections.defaultdict(list)
            previous: Optional[dict] = None
            for seq, char in enumerate(page.chars):
                char["seq"] = seq  # position in the content stream (neighbours have no space glyph between them)
                mcid = char.get("mcid")
                if mcid is None and previous is not None:
                    # a ligature and the letters after it can sit outside the marked content (see the converter)
                    size = char.get("size") or 10
                    if abs(char["top"] - previous["top"]) <= 0.5 * size and -0.5 * size <= char["x0"] - previous["x1"] <= 0.5 * size:
                        mcid = previous["mcid"]
                previous = dict(char, mcid=mcid) if mcid is not None else None
                if mcid is not None:
                    runs[mcid].append(char)
            self.mcid_chars[number] = {m: _column_major(chars) for m, chars in runs.items()}
            self.mcid_text[number] = {m: _run_text(chars) for m, chars in self.mcid_chars[number].items()}
            for word in page.extract_words(extra_attrs=["fontname", "mcid"]):
                count = len(tokens(word["text"]))
                if _ITALIC_RE.search(word["fontname"]):
                    self.italic_words += count
                elif _BOLD_RE.search(word["fontname"]):
                    self.bold_words += count
                    self._bold.append((
                        number, word.get("mcid"), count,
                        ((word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2),
                    ))

    def _image_pages(self) -> dict[int, float]:
        """Pages with pictures covering >= 3% of the page, mapped to the covered share.

        Text inside a picture (a pasted table, say) is not in the text layer, so
        the text and table checks cannot verify it.
        """
        found = {}
        for number, page in enumerate(self.plumber.pages, 1):
            area = page.width * page.height
            share = sum(i["width"] * i["height"] for i in page.images) / area
            if share >= 0.03:
                found[number] = share
        return found

    # -- tag structure ----------------------------------------------------------

    def _node_text(self, node: dict, page: Optional[int]) -> str:
        """Text under a node, leaving out nested tables (they are listed on their own)."""
        page = node.get("page_number") or page
        parts = [
            self.mcid_text.get(page, {}).get(mcid, "") for mcid in node.get("mcids") or []
        ]
        parts += [
            self._node_text(child, page)
            for child in node.get("children", [])
            if child["type"] != "Table"
        ]
        return " ".join(part for part in parts if part).strip()

    @staticmethod
    def _first_page(node: dict) -> Optional[int]:
        if node.get("page_number"):
            return node["page_number"]
        for child in node.get("children", []):
            page = PdfModel._first_page(child)
            if page:
                return page
        return None

    def _scan_ruled_tables(self) -> None:
        """For an untagged PDF, the tables drawn with ruling lines, read by pdfplumber (a lone box is not
        a table). Unlike tags this is a guess, so it is the same kind of evidence the converter uses."""
        boxes: dict[int, list[tuple[float, float, float, float]]] = collections.defaultdict(list)
        for number, page in enumerate(self.plumber.pages, 1):
            for found in page.find_tables():
                if len(found.cells) < 2:
                    continue
                rows = [[(cell or "") for cell in row] for row in found.extract()]
                if any(len(row) > 1 for row in rows):
                    last = self.tables[-1] if self.tables else None
                    # A table on the next page that starts with the rows the table above started with is its
                    # continuation under a repeated header: keep that header once.
                    if last is not None and last["page"] + 1 == number and last["rows"][0] != [] and found.bbox[1] < 0.25 * page.height:
                        head = 0
                        while (head < min(len(rows), len(last["rows"])) and any(cell_key(c) for c in rows[head])
                               and [cell_key(c) for c in rows[head]] == [cell_key(c) for c in last["rows"][head]]):
                            head += 1
                        if head:
                            for row in rows[:head]:
                                self.repeated_header_words += [w for c in row for w in tokens(c)]
                            last["rows"].extend(rows[head:])
                            last["page"], last["bottom"] = number, found.bbox[3] / page.height
                            boxes[number].append(found.bbox)
                            continue
                    # or it has no header of its own, and picks up at the top of the page where the last
                    # one stopped at the foot of the one before
                    if (last is not None and last["page"] + 1 == number and found.bbox[1] < 0.25 * page.height
                            and last["bottom"] > 0.75 and len(rows[0]) == len(last["rows"][0])):
                        last["rows"].extend(rows)
                        last["page"], last["bottom"] = number, found.bbox[3] / page.height
                        boxes[number].append(found.bbox)
                        continue
                    self.tables.append({"rows": rows, "page": number, "bottom": found.bbox[3] / page.height})
                    boxes[number].append(found.bbox)
        # Bold in a table is header style, not emphasis in the text (an untagged PDF has no TH tags).
        self.bold_words = sum(
            n for page, _, n, (x, y) in self._bold
            if not any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes.get(page, []))
        )

    def _scan_layout_order(self) -> None:
        """Words per page in reading order with the ruled tables left out. A table's text sits in a PDF's
        drawing order, which need not be row by row; the table check covers tables instead."""
        pages: list[list[tuple[str, bool]]] = []
        seen: collections.Counter[str] = collections.Counter()
        for page in self.plumber.pages:
            boxes = [f.bbox for f in page.find_tables() if len(f.cells) >= 2]
            rows = []
            for line in page.extract_text_lines(return_chars=False):
                inside = any(
                    b[0] - 1 <= line["x0"] and line["x1"] <= b[2] + 1 and b[1] - 1 <= line["top"] and line["bottom"] <= b[3] + 1
                    for b in boxes
                )
                rows.append((line["text"], inside))
            pages.append(rows)
            seen.update({
                self._line_key(t) for i, (t, _) in enumerate(rows)
                if t.strip() and (self._line_key(t) != "#" or i < 2 or i >= len(rows) - 3)
            })
        threshold = max(3, int(0.6 * len(pages)))
        furniture = {k for k, n in seen.items() if n >= threshold}
        self.layout_order_words = [
            tokens(" ".join(
                t for i, (t, inside) in enumerate(rows)
                if not inside and not self._is_furniture(t, i, len(rows), furniture)
            ))
            for rows in pages
        ]

    def _scan_structure(self) -> None:
        try:
            tree = paged_structure_tree(self.plumber)
        except Exception:  # untagged or unreadable structure
            tree = []
        if not tree:
            return
        self.tagged = True

        header_mcids: set[tuple[int, int]] = set()

        def header_cells(node: dict, page: Optional[int]) -> None:
            page = node.get("page_number") or page
            where, previous = page, None
            for mcid in node.get("mcids") or []:
                if previous is not None and mcid < previous:
                    where = (where or 0) + 1
                previous = mcid
                header_mcids.add((where or 0, mcid))
            for child in node.get("children", []):
                header_cells(child, page)

        repeated: set[tuple[int, int]] = set()  # marked content of header rows a PDF repeats on each page

        def keys_of(node: dict, page: Optional[int]) -> list[tuple[int, int]]:
            page = node.get("page_number") or page  # a cell states its own page; its row and table may not
            found, where, previous = [], page, None
            if node.get("mcid_pages"):  # the tree states each id's page
                found.extend((p or page or 0, m) for p, m in node["mcid_pages"])
            else:
                for mcid in node.get("mcids") or []:
                    if previous is not None and mcid < previous:
                        where = (where or 0) + 1
                    previous = mcid
                    found.append((where or 0, mcid))
            for child in node.get("children", []):
                found.extend(keys_of(child, page))
            return found

        def last_page_of(node: dict, page: Optional[int]) -> int:
            return max((w for w, _ in keys_of(node, page)), default=self._first_page(node) or page or 0)

        def visit(node: dict, page: Optional[int]) -> None:
            page = node.get("page_number") or page
            kind = node["type"]
            if kind == "TH":
                header_cells(node, page)
            if kind == "LI":
                self.list_items += 1
            if kind == "Table" and node.get("children"):
                trs = []  # rows sit directly under the table, or under THead, TBody and TFoot
                for part in node["children"]:
                    if part["type"] == "TR":
                        trs.append(part)
                    elif part["type"] in ("THead", "TBody", "TFoot"):
                        trs.extend(r for r in part.get("children", []) if r["type"] == "TR")
                rows = [[self._node_text(cell, page) for cell in row.get("children", [])] for row in trs]
                is_header = [bool(row.get("children")) and all(c["type"] == "TH" for c in row["children"]) for row in trs]
                # A one-column "table" is a layout wrapper (captions, pictures), unless it has a header row
                # and more than one row.
                if rows and (any(len(row) > 1 for row in rows) or (len(rows) >= 2 and any(is_header))):
                    head = 0
                    while head < len(rows) and is_header[head]:
                        head += 1
                    last = self.tables[-1] if self.tables else None
                    if (not head and rows and last is not None and last["rows"]
                            and (self._first_page(node) or page or 0) == (last["last_page"] or last["page"] or 0) + 1
                            and sum(1 for c in rows[0] if cell_key(c)) >= 2
                            and [cell_key(c) for c in rows[0]] == [cell_key(c) for c in last["rows"][0]]):
                        # Some producers tag the header they repeat on the next page as a plain row
                        head = 1
                        is_header[0] = True
                        last["head"] = [[cell_key(c) for c in rows[0]]]
                    key = [[cell_key(c) for c in row] for row in rows[:head]]
                    # The header of a page's part of the table repeats the one above: Chrome writes a Table
                    # per page, Word and Prince repeat the header rows inside one. Keep it once.
                    drop: list[int] = []
                    if head and last is not None and _same_header(last["head"], key) and (
                        (self._first_page(node) or page or 0) == (last["last_page"] or last["page"] or 0) + 1
                    ):
                        drop = list(range(head))
                    i = head
                    while head and i + head <= len(rows):
                        if all(is_header[i:i + head]) and _same_header(key, [[cell_key(c) for c in r] for r in rows[i:i + head]]):
                            drop += range(i, i + head)
                            i += head
                        else:
                            i += 1
                    for index in drop:
                        repeated.update(keys_of(trs[index], page))
                        self.tag_repeated_words += [w for c in rows[index] for w in tokens(c)]
                    kept = [row for n, row in enumerate(rows) if n not in set(drop)]
                    if drop and last is not None and _same_header(last["head"], key) and drop[0] == 0 and (
                        (self._first_page(node) or page or 0) == (last["last_page"] or last["page"] or 0) + 1
                    ):
                        last["rows"].extend(kept)  # the rest of the table above
                        last["last_page"] = last_page_of(node, page)
                    else:
                        self.tables.append({"rows": kept, "page": self._first_page(node) or page,
                                            "head": key, "last_page": last_page_of(node, page)})
            for child in node.get("children", []):
                visit(child, page)

        for root in tree:
            visit(root, None)
        # A table header cell is bold by style, not by emphasis in the text.
        self.bold_words = sum(n for page, mcid, n, _ in self._bold if (page, mcid) not in header_mcids)

        pieces: dict[int, list[str]] = collections.defaultdict(list)
        runs: list[tuple[int, int, str]] = []

        def collect(node: dict, page: Optional[int]) -> None:
            if node["type"] in ("TOC", "TOCI"):  # a contents list is rebuilt from the headings
                return
            page = node.get("page_number") or page
            where, previous = page, None
            states = [(p or page, m) for p, m in node["mcid_pages"]] if node.get("mcid_pages") else None
            for n, mcid in enumerate(node.get("mcids") or []):
                if states is not None:
                    where = states[n][0]
                elif previous is not None and mcid < previous:  # marked content restarts on a new page
                    where = (where or 0) + 1
                previous = mcid
                text = self.mcid_text.get(where or 0, {}).get(mcid, "")
                if text and where and (where, mcid) not in repeated:
                    pieces[where].append(text)
                    runs.append((where, mcid, text))
            for child in node.get("children", []):
                collect(child, page)

        for root in tree:
            collect(root, None)
        if pieces:
            self.tag_page_words = [
                tokens(" ".join(pieces.get(n, []))) for n in range(1, self.page_count + 1)
            ]
            self.tag_runs = [(page, mcid, tokens(text)) for page, mcid, text in runs]
            self.continuations = _continuation_runs(tree)


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------


_CELL_ORDER = 0.99  # share of a continuation run that must read in order inside one cell to be judged there


def _judge_continuations(pdf: PdfModel, adoc: AsciiDocModel) -> dict[tuple[int, int], dict[str, int]]:
    """Judge each continuation run cell by cell, against the AsciiDoc cell it belongs to.

    The tags list a cut cell's first part with the rest of that page and its remainder with the next page, so
    against the converter's whole cell the order differs through no fault of the output. The remainder is
    checked on its own instead: cut into the cells it holds, each judged for order inside the AsciiDoc cell
    sharing most of its words (never against the whole document, where common words would match in any
    order). A run that does not cut into cells reading in order is left to the main check."""
    if not pdf.continuations:
        return {}
    cells = [
        (collections.Counter(words), words)
        for table in adoc.tables for row in table["rows"] for cell in row if (words := tokens(cell))
    ]
    judged: dict[tuple[int, int], dict[str, int]] = {}
    for page, mcid, words in pdf.tag_runs:
        if (page, mcid) not in pdf.continuations or not words:
            continue
        total = ordered = 0
        pieces = _split_cells(pdf.mcid_chars.get(page, {}).get(mcid, []))
        for piece in pieces:
            piece_words = tokens(_run_text(piece))
            if not piece_words:
                continue
            counts = collections.Counter(piece_words)
            best = max(cells, key=lambda c: sum((counts & c[0]).values()), default=None)
            total += len(piece_words)
            ordered += _in_order(piece_words, best[1]) if best else 0
        if total and ordered >= _CELL_ORDER * total:
            judged[(page, mcid)] = {"page": page, "words": total, "in_order": ordered, "cells": len(pieces)}
    return judged


def check_text(pdf: PdfModel, adoc: AsciiDocModel) -> dict[str, Any]:
    # A tagged PDF's tag tree gives the expected words in reading order, leaving out untagged text
    # (letterhead, headers, footers) and contents lists. Its drawing order is not used: it can put a
    # table after the paragraphs that follow it on the page.
    adoc_order = adoc.words
    per_cell: dict[tuple[int, int], dict[str, int]] = {}
    if pdf.tag_page_words is not None:
        # The page a table continues on is judged cell by cell where it can be (see _judge_continuations);
        # the rest, and every word's presence, is judged as a whole.
        per_cell = _judge_continuations(pdf, adoc)
        pages: dict[int, list[str]] = collections.defaultdict(list)
        for page, mcid, words in pdf.tag_runs:
            if (page, mcid) not in per_cell:
                pages[page] += words
        ordered = [pages.get(n, []) for n in range(1, pdf.page_count + 1)]
        pdf_tokens = "tags"
    elif pdf.layout_order_words is not None:
        # Untagged, with ruled tables: judge order on the text between the tables, in page order.
        ordered, adoc_order, pdf_tokens = pdf.layout_order_words, adoc.words_outside_tables, "pdfium"
    else:
        ordered = pdf.page_words
        pdf_tokens = None
    order_tokens = [(w, page) for page, words in enumerate(ordered, 1) for w in words]
    if pdf_tokens == "pdfium":
        pdf_tokens = [(w, page) for page, words in enumerate(pdf.page_words, 1) for w in words]
    elif pdf_tokens == "tags":
        pdf_tokens = [(w, page) for page, words in enumerate(pdf.tag_page_words, 1) for w in words]
    else:
        pdf_tokens = order_tokens
    matcher = difflib.SequenceMatcher(
        None, [w for w, _ in order_tokens], adoc_order, autojunk=False
    )
    in_order = [False] * len(order_tokens)
    for block in matcher.get_matching_blocks():
        for i in range(block.a, block.a + block.size):
            in_order[i] = True

    pdf_counts = collections.Counter(w for w, _ in pdf_tokens)
    repeated = collections.Counter(pdf.repeated_header_words)
    if pdf.tag_page_words is None:  # the text layer has a table's repeated header each time; the tags already leave it out
        repeated += collections.Counter(pdf.tag_repeated_words)
    pdf_counts = pdf_counts - repeated if repeated else pdf_counts
    adoc_counts = collections.Counter(adoc.words)
    missing = pdf_counts - adoc_counts
    extra = adoc_counts - pdf_counts
    pdf_total, adoc_total = sum(pdf_counts.values()), len(adoc.words)

    per_page = []
    for page in range(1, pdf.page_count + 1):
        flags = [in_order[i] for i, (_, p) in enumerate(order_tokens) if p == page]
        cells = [r for r in per_cell.values() if r["page"] == page]
        per_page.append(
            {"page": page, "words": len(flags) + sum(r["words"] for r in cells),
             "in_order": sum(flags) + sum(r["in_order"] for r in cells)}
        )
    in_cells = {"runs": len(per_cell), "words": sum(r["words"] for r in per_cell.values()),
                "in_order": sum(r["in_order"] for r in per_cell.values())}
    return {
        "pdf_words": pdf_total,
        "adoc_words": adoc_total,
        "content_recall": 1 - sum(missing.values()) / max(pdf_total, 1),
        "content_excess": sum(extra.values()) / max(pdf_total, 1),
        "order_recall": (sum(in_order) + in_cells["in_order"]) / max(len(order_tokens) + in_cells["words"], 1),
        "in_cells": in_cells,
        "missing": missing.most_common(12),
        "extra": extra.most_common(12),
        "per_page": per_page,
        "image_pages": {str(k): round(v, 2) for k, v in pdf.image_pages.items()},
        "furniture_lines": sorted(pdf.furniture)[:8],
    }


def _overlap(left: list[str], right: list[str]) -> int:
    return sum((collections.Counter(left) & collections.Counter(right)).values())


def _join_whole_cells(rows: list[list[str]], known: set[str]) -> list[list[str]]:
    """Join neighbouring tag cells that read, together, as exactly one AsciiDoc cell.

    A producer can split a cell the page draws as one (a label spanning two columns) into two tagged cells,
    which the converter, writing what is drawn, keeps as one. The join must equal a converted cell exactly
    and neither part may be a converted cell itself, so a cell the converter lost cannot hide in it."""
    joined: list[list[str]] = []
    for row in rows:
        out: list[str] = []
        i = 0
        while i < len(row):
            for j in range(len(row), i + 1, -1):  # the longest join of at least two cells first
                parts = row[i:j]
                if (all(cell_key(c) for c in parts) and not any(cell_key(c) in known for c in parts)
                        and cell_key(" ".join(parts)) in known):
                    out.append(" ".join(parts))
                    i = j
                    break
            else:
                out.append(row[i])
                i += 1
        joined.append(out)
    return joined


def check_tables(pdf: PdfModel, adoc: AsciiDocModel) -> dict[str, Any]:
    if not pdf.tagged and not pdf.tables:
        return {"skipped": "PDF has no tag structure and no ruled tables; nothing to compare."}

    # Empty cells are left out: tagged PDFs carry placeholder cells for merged-away cells, and
    # an empty cell says nothing about the text.
    # Rows with a single filled cell are left out of the shape: they are spanning labels, footnotes
    # and lines of a merged cell that the tags list as rows of their own.
    # Cell text is compared as a multiset of characters: that survives lines of one merged cell being
    # joined, and words a PDF text layer splits ("P roduct"). Order is checked by the text check.
    def filled(rows: list[list[str]]) -> tuple[list[str], list[str], list[int]]:
        keys = [[cell_key(c) for c in row] for row in rows]
        counts = [sum(1 for k in row if k) for row in keys]
        letters = [ch for row in rows for c in row for w in tokens(c) for ch in w]
        return [k for row in keys for k in row if k], letters, [n for n in counts if n > 1]

    known = {key for t in adoc.tables for row in t["rows"] for c in row if (key := cell_key(c))}
    tagged = []
    for t in pdf.tables:
        rows_whole = _join_whole_cells(t["rows"], known)
        keys, letters, shape = filled(rows_whole)
        tagged.append({"keys": keys, "letters": letters, "shape": shape, "page": t.get("page"),
                       "rows": rows_whole})
    converted = []
    for t in adoc.tables:
        keys, letters, shape = filled(t["rows"])
        converted.append({"keys": keys, "letters": letters, "shape": shape, "spans": t["spans"],
                          "rows": t["rows"]})
    # Each AsciiDoc table belongs to the tagged table holding most of its cells,
    # so a PDF table split across pages may be several AsciiDoc tables.
    assigned: dict[int, list[int]] = collections.defaultdict(list)
    held: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)  # keys placed so far
    orphans = []
    for n, table in enumerate(converted):
        best, best_score = None, 0.0
        for m, ref in enumerate(tagged):
            # Tables that repeat a header (a table continued over several pages) must not all pile onto
            # the first one: a table whose cells are already accounted for is passed over.
            if sum((held[m] & collections.Counter(ref["keys"])).values()) >= 0.85 * max(len(ref["keys"]), 1):
                continue
            shared = _overlap(table["keys"], ref["keys"])
            # The AsciiDoc table may hold rows the tags leave out, so it also counts as a match when it
            # contains nearly all of the tagged table.
            score = max(shared / max(len(table["keys"]), 1), shared / max(len(ref["keys"]), 1)) if shared >= 2 else 0.0
            if score > best_score:
                best, best_score = m, score
        if best is not None and best_score >= 0.6:
            assigned[best].append(n)
            held[best].update(table["keys"])
        else:
            orphans.append(n)

    # The tags can split one drawn cell in two (a table the producer tagged with more columns than the page draws).
    # Such a table cannot be judged against its tags, so it is left to the Columns check.
    grids = _ruled_grids(pdf)
    grid_keys = [g["keys"] for g in grids]
    split_tags = set()
    for m, ref in enumerate(tagged):
        best, score = _best_match(ref["keys"], grid_keys)
        tag_columns = max((len(r) for r in ref["rows"]), default=0)
        if best is not None and score >= 0.6 and tag_columns > max(grids[best]["columns"], grids[best]["with_text"]):
            split_tags.add(m)
    rows = []
    for m, ref in enumerate(tagged):
        mine = [converted[n] for n in assigned.get(m, [])]
        letters = [ch for t in mine for ch in t["letters"]]
        shape = [s for t in mine for s in t["shape"]]
        # Rows the tags leave out (header cells tagged straight onto the table) may be added, so score
        # how many tagged rows are found in order rather than how similar the two shapes are.
        matched = sum(
            b.size for b in difflib.SequenceMatcher(None, ref["shape"], shape, autojunk=False).get_matching_blocks()
        )
        # A table with no row of two filled cells (a form with a blank value column) has no shape to find.
        shape_ratio = matched / len(ref["shape"]) if ref["shape"] else 1.0
        rows.append(
            {
                "table": m + 1,
                "page": ref["page"],
                "pdf_rows": len(ref["rows"]),
                "pdf_cells": sum(len(r) for r in ref["rows"]),
                "adoc_tables": len(mine),
                "adoc_rows": sum(len(t["rows"]) for t in mine),
                "adoc_cells": sum(len(r) for t in mine for r in t["rows"]),
                "cell_recall": _overlap(ref["letters"], letters) / max(len(ref["letters"]), 1),
                "shape_match": shape_ratio if mine else 0.0,
                "spans": sum(t["spans"] for t in mine),
                "first_cell": ref["rows"][0][0][:30] if ref["rows"] and ref["rows"][0] else "",
                "tags_split": m in split_tags,
            }
        )
    # A banner row (a row of one filled cell: "Fungi" over the rows that follow) adds a few letters, too few to
    # move a table's cell recall, so each is looked for by itself: as a cell of the table it was read in, or
    # anywhere in the AsciiDoc text. A banner found nowhere is a loss.
    text_keys = "".join(cell_key(w) for w in adoc.words)
    banners = {"total": 0, "elsewhere": [], "missing": []}
    for m, ref in enumerate(tagged):
        mine_keys = {k for n in assigned.get(m, []) for k in converted[n]["keys"]}
        for row in ref["rows"]:
            filled_cells = [c for c in row if cell_key(c)]
            if len(filled_cells) != 1 or len(row) < 2:
                continue
            key, text = cell_key(filled_cells[0]), " ".join(filled_cells[0].split())
            if len(key) < 3:
                continue
            banners["total"] += 1
            if key in mine_keys:
                continue
            banners["elsewhere" if key in text_keys else "missing"].append(f"#{m + 1:02d} '{text[:40]}'")
    return {"tables": rows, "orphan_adoc_tables": orphans, "adoc_tables": len(converted), "banners": banners}


_LABELS = {"note", "notes", "notice", "tip", "hint", "important", "attention", "warning", "danger", "caution"}
_CAPTION_LINE_RE = re.compile(r"^(Table|Figure|Fig\.|Chart|Exhibit|Diagram)\s+([A-Z]?\d+(?:[.-]\d+)*[A-Za-z]?)\s*[.:\u2013\u2014-]\s*\S")
_WEB = ("http://", "https://", "mailto:", "ftp://")


def _drawn_edges(cells: list[tuple[float, float, float, float]], tolerance: float = 7.0, support: float = 0.5) -> list[float]:
    """Columns a ruled table draws: the vertical edges its cells share, less one. An edge counts when cell sides
    along it cover at least half the table's height, so a stray stroke or the jitter of borders drawn row by row
    adds no column; two strokes a few points apart (a thick or double rule) are one edge."""
    sides = sorted([(c[0], c[1], c[3]) for c in cells] + [(c[2], c[1], c[3]) for c in cells])
    groups: list[list[tuple[float, float, float]]] = []
    for side in sides:
        if groups and side[0] - groups[-1][-1][0] <= tolerance:
            groups[-1].append(side)
        else:
            groups.append([side])
    height = (max(c[3] for c in cells) - min(c[1] for c in cells)) or 1.0
    kept: list[float] = []
    for group in groups:
        covered, end = 0.0, float("-inf")
        for top, bottom in sorted((a, b) for _, a, b in group):
            top = max(top, end)
            if bottom > top:
                covered += bottom - top
                end = bottom
        if covered / height >= support:
            kept.append(sum(x for x, _, _ in group) / len(group))
    return kept


def _drawn_columns(edges: list[float], words: list[dict[str, Any]]) -> tuple[int, int]:
    """(columns between the drawn edges, those of them with text in): a strip with no text (a gutter beside a
    rotated label, a margin of a boxed table) is drawn but is not a column of the table's content."""
    middles = [(w["x0"] + w["x1"]) / 2 for w in words]
    return len(edges) - 1, sum(1 for a, b in zip(edges, edges[1:]) if any(a <= m <= b for m in middles))


def _ruled_grids(pdf: PdfModel) -> list[dict[str, Any]]:
    """Every ruled table of the PDF with the columns its borders draw (read once)."""
    if getattr(pdf, "_grids", None) is None:
        grids = []
        for number, page in enumerate(getattr(getattr(pdf, "plumber", None), "pages", []), 1):
            page_words = page.extract_words()
            for found in page.find_tables():
                if len(found.cells) < 2:
                    continue
                edges = _drawn_edges([tuple(c) for c in found.cells])
                inside = [w for w in page_words if found.bbox[0] <= w["x0"] and w["x1"] <= found.bbox[2]
                          and found.bbox[1] <= w["top"] and w["bottom"] <= found.bbox[3]]
                columns, with_text = _drawn_columns(edges, inside)
                rows = found.extract()
                keys = [k for row in rows for c in row if (k := cell_key(c or ""))]
                if columns >= 2 and len(keys) >= 2:
                    first = next((c for row in rows for c in row if c and c.strip()), "")
                    grids.append({"page": number, "columns": columns, "with_text": with_text, "keys": keys,
                                  "first_cell": " ".join(first.split())[:30]})
        pdf._grids = grids
    return pdf._grids


def _best_match(keys: list[str], candidates: list[list[str]]) -> tuple[Optional[int], float]:
    best, best_score = None, 0.0
    for n, other in enumerate(candidates):
        shared = _overlap(other, keys)
        score = max(shared / max(len(other), 1), shared / max(len(keys), 1)) if shared >= 2 else 0.0
        if score > best_score:
            best, best_score = n, score
    return best, best_score


def check_columns(pdf: PdfModel, adoc: AsciiDocModel) -> dict[str, Any]:
    """The columns of each table the page draws against the columns of the AsciiDoc table holding its text.
    The tags cannot be the reference: a producer can tag one drawn cell as two, and then the tags and the AsciiDoc
    agree with each other and are both wrong. The drawn borders are the page's own account of its columns."""
    converted = [[k for row in t["rows"] for c in row if (k := cell_key(c))] for t in adoc.tables]
    checked, unmatched, wrong = 0, 0, []
    for grid in _ruled_grids(pdf):
        best, score = _best_match(grid["keys"], converted)
        if best is None or score < 0.6:
            unmatched += 1
            continue
        checked += 1
        if adoc.tables[best]["columns"] not in (grid["columns"], grid["with_text"]):
            wrong.append({"page": grid["page"], "pdf_columns": grid["columns"], "adoc_columns": adoc.tables[best]["columns"],
                          "first_cell": grid["first_cell"]})
    return {"checked": checked, "unmatched": unmatched, "wrong": wrong}


def _same_link(url: str) -> str:
    """A link target as comparable text: Pandoc reads ``mailto:x`` as plain ``x``, and hosts ignore case."""
    return url.replace("%20", " ").strip().removeprefix("mailto:").rstrip("/").lower()


def check_extras(pdf_path: Path, adoc_path: Path, adoc: AsciiDocModel) -> dict[str, Any]:
    """Links, pictures, captions and callouts, counted in the PDF and in the AsciiDoc."""
    import pdfplumber

    source = adoc_path.read_text(encoding="utf-8")
    result: dict[str, Any] = {}
    links: set[str] = set()  # one link wrapped over two lines is two annotations: compare distinct targets
    labels = 0
    captions: set[str] = set()
    pictures = 0
    drawn: collections.Counter[tuple] = collections.Counter()
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            for note in page.annots or []:
                uri = note.get("uri")
                in_band = note["bottom"] > 0.93 * page.height or note["top"] < 0.07 * page.height
                if isinstance(uri, str) and uri.lower().startswith(_WEB) and not in_band:  # not a running header or footer
                    links.add(_same_link(uri))
            words = page.extract_words(extra_attrs=["fontname"])
            previous = None
            for w in words:
                bare = w["text"].rstrip(":").lower()
                if bare not in _LABELS or not _BOLD_RE.search(w["fontname"]):
                    continue
                if any(o is not w and abs(o["top"] - w["top"]) < 3 and o["x1"] <= w["x0"] + 0.5 and w["x0"] - o["x1"] < 20
                       for o in words):
                    continue  # a word inside a line of text: "Disclaimers and notes" is a heading
                if previous is None or abs(w["top"] - previous["top"]) > 4 or w["x0"] - previous["x1"] > 20:
                    labels += 1  # "Note Important:" on one line is one callout: only the first label counts
                previous = w
            for line in (page.extract_text() or "").split("\n"):
                match = _CAPTION_LINE_RE.match(line.strip())
                if match:
                    captions.add(f"{match.group(1).replace('Fig.', 'Figure')} {match.group(2)}")
            for image in page.images:
                if (image["x1"] - image["x0"]) * (image["bottom"] - image["top"]) >= 150 \
                        and min(image["x1"] - image["x0"], image["bottom"] - image["top"]) >= 8:
                    drawn[tuple(round(image[k]) for k in ("x0", "top", "x1", "bottom"))] += 1
                    pictures += 1
            # drawings: groups of three or more curves lying within a few points of one another
            groups: list[list[tuple]] = []
            for curve in page.curves:
                box = (curve["x0"], curve["top"], curve["x1"], curve["bottom"])
                if box[2] - box[0] > 0.5 * page.width:
                    continue
                joined = [box]
                for group in groups[:]:
                    if any(not (box[2] + 6 < o[0] or o[2] + 6 < box[0] or box[3] + 6 < o[1] or o[3] + 6 < box[1]) for o in group):
                        joined += group
                        groups.remove(group)
                groups.append(joined)
            for group in groups:
                if len(group) >= 3 and max(b[2] for b in group) - min(b[0] for b in group) >= 10 \
                        and max(b[3] for b in group) - min(b[1] for b in group) >= 10:
                    key = (round(min(b[0] for b in group)), round(min(b[1] for b in group)),
                           round(max(b[2] for b in group)), round(max(b[3] for b in group)))
                    drawn[("vector",) + key] += 1
                    pictures += 1
        repeated = sum(count for count in drawn.values() if count >= 3)  # running headers and footers
    found = {_same_link(u) for u in adoc.links}
    result["links_pdf"] = len(links)
    result["links_adoc"] = len(found & links)
    result["links_missing"] = sorted(links - found)
    result["picture_count_pdf"] = pictures - repeated
    result["picture_count_adoc"] = len(adoc.image_urls) + source.count("// OCR transcription of")
    blank = []
    for url in adoc.image_urls:
        target = (adoc_path.parent / url)
        if target.is_file() and _blank_image(target):
            blank.append(url)
    result["blank_images"] = blank
    titled = set()
    for match in re.finditer(r"^\.(Table|Figure|Chart|Exhibit|Diagram)\s+([A-Z]?\d+(?:[.-]\d+)*[A-Za-z]?)\s*[.:\u2013\u2014-]", source, re.MULTILINE):
        titled.add(f"{match.group(1)} {match.group(2)}")
    result["captions_pdf"] = len(captions)
    result["captions_untitled"] = sorted(captions - titled)
    result["callouts_pdf"] = labels
    result["callouts_adoc"] = len(re.findall(
        r"^(?:(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION): |\[(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)(?:,[^\]]*)?\]$)", source, re.MULTILINE))
    return result


def _blank_image(path: Path) -> bool:
    """A picture with nothing to see: wholly transparent, or one flat colour."""
    try:
        from PIL import Image

        image = Image.open(path)
        if "A" in image.getbands() and image.getchannel("A").getextrema()[1] == 0:
            return True
        extrema = image.convert("RGB").getextrema()
        return all(lo == hi for lo, hi in extrema)
    except Exception:
        return False


class _HtmlWords(html.parser.HTMLParser):
    """The text of an Asciidoctor page, a word apart wherever a block, a cell or a raised mark begins or ends."""

    _APART = {"p", "div", "td", "th", "tr", "li", "br", "sup", "sub", "h1", "h2", "h3", "h4", "h5", "h6",
              "caption", "dt", "dd", "table", "ul", "ol", "pre", "blockquote", "figcaption"}
    _SKIP = {"style", "script", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1
        if tag in self._APART:
            self.parts.append(" ")
        if tag == "img":  # Pandoc reads a picture's alternative text as words, so the page's is its alt too
            self.parts.append(" " + str(dict(attrs).get("alt") or "") + " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip = max(self._skip - 1, 0)
        if tag in self._APART:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def check_rendering(adoc_path: Path, adoc: AsciiDocModel) -> dict[str, Any]:
    """A second reader of the AsciiDoc. Pandoc reads a line Asciidoctor throws away (a paragraph that opens with
    ``[`` and ends with ``]`` is a block attribute list to Asciidoctor, which prints nothing of it), so the text
    check can pass on words no rendered page has. The AsciiDoc is rendered with Asciidoctor and each word Pandoc
    read is looked for in its page; a run of three or more missing in a row is a paragraph that did not render."""
    import shutil
    import subprocess

    if not shutil.which("asciidoctor"):
        return {"skipped": "asciidoctor is not installed"}
    done = subprocess.run(["asciidoctor", "-q", "-o", "-", str(adoc_path)], capture_output=True, text=True)
    if done.returncode != 0:
        return {"skipped": "asciidoctor failed: " + (done.stderr.strip().splitlines() or ["?"])[-1]}
    reader = _HtmlWords()
    reader.feed(done.stdout)
    available = collections.Counter(tokens("".join(reader.parts)))
    missing: list[str] = []
    runs: list[list[str]] = []
    run: list[str] = []
    for word in adoc.words:
        if available[word] > 0:
            available[word] -= 1
            if run:
                runs.append(run)
                run = []
        else:
            missing.append(word)
            run.append(word)
    if run:
        runs.append(run)
    # symbols alone ('+' where Pandoc reads a passthrough as characters and Asciidoctor prints the one inside) are not text
    lost = [r for r in runs if sum(1 for w in r if w[:1].isalnum()) >= 3]
    return {"words": len(adoc.words), "missing": len(missing), "lost_runs": [" ".join(r[:12]) for r in lost]}


def check_structure(pdf: PdfModel, adoc: AsciiDocModel) -> dict[str, Any]:
    levels = collections.Counter(adoc.heading_levels)
    return {
        "pdf_list_items": pdf.list_items if pdf.tagged else None,
        "adoc_list_items": adoc.list_items,
        "heading_levels": dict(sorted(levels.items())),
        "headings_flat": len(adoc.heading_levels) > 5 and len(levels) == 1,
        "pdf_italic_words": pdf.italic_words,
        "pdf_bold_words": pdf.bold_words,
        "adoc_italic_words": adoc.emphasis_words["italic"],
        "adoc_bold_words": adoc.emphasis_words["bold"],
        "adoc_underline_words": adoc.emphasis_words["underline"],
        "adoc_superscripts": adoc.emphasis_words["super"],
    }


def check_appearance(
    source: Path, rendered: Path, diff_dir: Optional[Path]
) -> dict[str, Any]:
    import cv2
    import numpy as np
    import pypdfium2 as pdfium

    size = (360, 480)

    def ink(page: Any) -> Any:
        image = page.render(scale=1).to_pil().convert("L").resize(size)
        gray = 1.0 - np.asarray(image, dtype="float32") / 255.0
        return cv2.GaussianBlur(gray, (0, 0), 2.5), image

    def correlation(a: Any, b: Any) -> float:
        a, b = a - a.mean(), b - b.mean()
        denominator = float(np.sqrt((a * a).sum() * (b * b).sum()))
        if denominator:
            return float((a * b).sum() / denominator)
        # A page with no ink at all matches only another blank page.
        return 1.0 if not a.any() and not b.any() else 0.0

    left, right = pdfium.PdfDocument(str(source)), pdfium.PdfDocument(str(rendered))
    scores = []
    for i in range(min(len(left), len(right))):
        (a, a_img), (b, b_img) = ink(left[i]), ink(right[i])
        scores.append(correlation(a, b))
        if diff_dir:
            diff_dir.mkdir(parents=True, exist_ok=True)
            canvas = np.hstack([np.asarray(a_img), np.asarray(b_img)])
            cv2.imwrite(str(diff_dir / f"page-{i + 1:02d}.png"), canvas)
    result = {
        "source_pages": len(left),
        "rendered_pages": len(right),
        "page_scores": scores,
        "mean_score": sum(scores) / max(len(scores), 1),
    }
    left.close()
    right.close()
    return result


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Data integrity: numbers, units, comparators, identifiers, symbols
# --------------------------------------------------------------------------


def _pdf_segments(chars: list[dict]) -> list[tuple[str, float]]:
    """Texts of runs of characters in content-stream order, cut where the layout jumps (another cell or column).

    This is deliberately not the converter's reading: no sorting by position, so a clipped line cannot be
    interleaved, and a word wrapped in the middle (neighbours in the stream, so no space glyph was written
    between them) stays one word. Characters clipped out of view are not read. Text is decoded with the font's
    own encoding for symbol fonts (see data_integrity.decode_glyph)."""
    segments: list[tuple[str, float]] = []
    out: list[str] = []
    top = 0.0
    previous: Optional[dict] = None
    left = line_left = 0.0

    def flush() -> None:
        nonlocal out
        if out:
            segments.append(("".join(out), top))
        out = []

    for char in sorted(chars, key=lambda c: c["seq"]):
        if char.get("visible", 1.0) < 0.5:
            continue
        text = decode_glyph(char["text"], char.get("fontname") or "")[0]
        if not text.strip():
            if previous is not None:
                out.append(" ")
            previous = char if previous is not None else None
            continue
        size = max(char.get("size") or 10, 1.0)
        if previous is None or not out:
            flush()
            left = line_left = char["x0"]
            top = char["top"]
        elif abs(char["top"] - previous["top"]) <= 0.5 * size:
            gap = char["x0"] - previous["x1"]
            if gap < -0.5 * size or gap > 2.5 * size:
                flush()
                left = line_left = char["x0"]
                top = char["top"]
            elif gap > 0.18 * size + max(previous.get("charspace_pt") or 0.0, 0.0) and out[-1] != " ":
                out.append(" ")
        else:
            below = 0 < char["top"] - previous["top"] < 2.2 * size
            if not (below and abs(char["x0"] - left) < 3 * size):
                flush()
                left = line_left = char["x0"]
                top = char["top"]
            else:
                digits = 0
                for piece in reversed(out):
                    if not piece.isdigit():
                        break
                    digits += 1
                # no space glyph between two neighbours of the stream: a digit run too long for its cell, or a
                # hyphenated identifier broken after its hyphen ("TBIL-5903-" / "1")
                glue = (char["seq"] == previous["seq"] + 1 and abs(char["x0"] - left) <= 3.0 and (
                    (text[:1].isdigit() and out[-1].isdigit() and digits >= 10)
                    or (previous["text"] in ("-", "‐", "‑") and text[:1].isalnum())))
                if not glue and out[-1] != " ":
                    out.append(" ")
                line_left = char["x0"]
        out.append(text)
        previous = char
    flush()
    return segments


def _underlined_comparators(page: Any, number: int) -> list[tuple[int, str, str]]:
    """Signs "<" and ">" with a thin rule under them exactly as wide as the sign (an author's way of writing
    "≤" and "≥"): (page, sign, text around it)."""
    rules = []
    for kind in ("rects", "lines", "curves"):
        for item in getattr(page, kind):
            if item["bottom"] - item["top"] <= 1.5 and item["x1"] - item["x0"] >= 2:
                rules.append(((item["top"] + item["bottom"]) / 2, item["x0"], item["x1"]))
    found = []
    chars = [c for c in page.chars if c.get("visible", 1.0) >= 0.5]
    for i, c in enumerate(chars):
        if c["text"] not in ("<", ">"):
            continue
        for y, x0, x1 in rules:
            if (abs(x0 - c["x0"]) <= 1.0 and abs(x1 - c["x1"]) <= 1.0 and (x1 - x0) <= 1.3 * (c["x1"] - c["x0"])
                    and c["bottom"] - 0.35 * c["size"] <= y <= c["bottom"] + 0.3 * c["size"]):
                near = "".join(d["text"] for d in chars[max(i - 12, 0): i + 8])
                found.append((number, c["text"], near))
                break
    return found


def check_data(pdf: PdfModel, adoc: AsciiDocModel, adoc_path: Path) -> DataReport:
    """Data findings: zero-tolerance comparison of numbers, units, comparators and identifiers between the PDF's
    characters and the AsciiDoc, plus every place the text layer or the output cannot be trusted. Not gate
    failures: each is a decision for a person."""
    report = DataReport(pdf.path.name)
    text = adoc_path.read_text(encoding="utf-8")

    # 1. the output itself: what the word tokenizer cannot see (private-use, U+FFFD, (cid:N)) and broken identifiers
    for code, message, token in scan_text(text):
        report.add(code, CHECK, message, needle=token)
    marked = sum(1 for line in text.split("\n") if line.startswith("// DATA-CHECK [check]"))
    if marked:
        report.add("DATA-CHECK-COMMENTS", CHECK,
                   f"{marked} `// DATA-CHECK` comment(s) are in the AsciiDoc: the converter flagged these places and "
                   f"they stay open until the user has decided about each (then delete the comments)")

    # 2. the PDF: fonts, glyphs, invisible text, underlined signs; and the data tokens per page
    core: list[tuple[int, str, float]] = []  # what the AsciiDoc must hold: the tagged text, or all text
    every: list[tuple[int, str, float]] = []  # what it may hold: every character of every page
    visible = invisible = 0
    fonts: dict[tuple[str, str], dict] = {}
    for number, page in enumerate(pdf.plumber.pages, 1):
        chars = page.chars
        if pdf.tagged:
            allowed = {(p, m) for p, m, _ in pdf.tag_runs}
            chars = [c for m, run in pdf.mcid_chars.get(number, {}).items() if (number, m) in allowed for c in run]
        for c in page.chars:
            if not c["text"].strip():
                continue
            visible += 1
            invisible += c.get("render_mode") == 3
            key = (c.get("fontname") or "", c.get("font_cmap") or "")
            entry = fonts.setdefault(key, {"pages": set(), "count": 0, "sample": "", "decoded": 0})
            entry["pages"].add(number)
            entry["count"] += 1
            if len(entry["sample"]) < 30:
                entry["sample"] += c["text"]
            new, changes = decode_glyph(c["text"], key[0])
            entry["decoded"] += sum(1 for kind, _, _ in changes if kind in ("symbol", "private"))
            for kind, before, after in changes:
                if kind == "unknown":
                    report.add("UNREADABLE-GLYPH", CHECK,
                               f"glyph U+{ord(before):04X} (font {key[0]}) has no decoding; it is not text", page=number)
        for number_, sign, near in _underlined_comparators(page, number):
            report.add("UNDERLINED-COMPARATOR", CHECK,
                       f"a {sign!r} has a rule exactly its own width under it (usually written for "
                       f"{'≤' if sign == '<' else '≥'!r}); check the page image", page=number_, needle=near)
        cid = "".join(c["text"] for c in page.chars if CID_RE.fullmatch(c["text"]))
        if cid:
            report.add("CID-GLYPH", CHECK, f"the PDF's text layer holds undecodable glyphs {cid[:60]} (no font map)", page=number)
        hidden = "".join(c["text"] for c in page.chars if c.get("visible", 1.0) < 0.5 and c["text"].strip())
        if hidden:
            report.add("HIDDEN-TEXT", CHECK,
                       f"text clipped out of view on the page, absent from the data comparison: {hidden[:80]!r}", page=number)
        everything = [(number, t, top) for t, top in _pdf_segments(page.chars)]
        every += everything
        core += [(number, t, top) for t, top in _pdf_segments(chars)] if pdf.tagged else everything
    # running headers and footers: a segment that repeats at one height on half the pages (or that the text check
    # already knows as furniture) is allowed in the AsciiDoc but not required of it
    seen: collections.Counter[tuple[str, int]] = collections.Counter()
    for key in {(re.sub(r"\d+", "#", t.lower()), round(top / 4), n) for n, t, top in every}:
        seen[key[:2]] += 1
    repeating = {key for key, count in seen.items() if count >= max(2, -(-pdf.page_count // 2))}

    def furniture(text: str, top: float) -> bool:
        return (re.sub(r"\d+", "#", text.lower()), round(top / 4)) in repeating or PdfModel._line_key(text) in pdf.furniture

    segments = [(n, t) for n, t, top in core if not furniture(t, top)]
    for (font, cmap), entry in sorted(fonts.items()):
        from data_integrity import DINGBAT_FONT_RE, SYMBOL_FONT_RE
        symbolic = bool(SYMBOL_FONT_RE.search(font) or DINGBAT_FONT_RE.search(font))
        if cmap != "none" and not symbolic:
            continue
        pages = ", ".join(f"p{n}" for n in sorted(entry["pages"]))
        if cmap == "none":
            report.add("FONT-NO-TEXT-MAP", CHECK,
                       f"font {font} has no map from glyph codes to text ({entry['count']} characters on {pages}, "
                       f"e.g. {entry['sample'].strip()!r}); what it spells is a guess")
        else:
            report.add("FONT-EXPOSURE", INFO,
                       f"symbol font {font}: {entry['count']} characters on {pages} (e.g. {entry['sample'].strip()!r}), "
                       f"{entry['decoded']} decoded from the Symbol encoding. Extractors read the font's ToUnicode map "
                       f"and agree even when it is wrong: compare these places with the page image")
    if invisible:
        share = invisible / max(visible, 1)
        scan = {n: [] for n in range(1, pdf.page_count + 1)}
        flat = sorted({t for _, seg in segments for kinds in data_tokens(seg).values() for t in kinds})
        if share >= 0.5:
            report.add("SCAN-OCR-LAYER", CHECK,
                       f"this PDF is a scan: {invisible} of its {visible} characters are invisible OCR text. The text layer "
                       f"is unverified for every number, unit and identifier (stamps, handwriting, logos, 0/O, 1/l/I, stray "
                       f"spaces); check these against the page images ({len(flat)} tokens): {', '.join(flat[:40])}"
                       + (" ..." if len(flat) > 40 else ""))
        else:
            report.add("INVISIBLE-TEXT", CHECK, f"{invisible} characters are invisible text (render mode 3)")
        report.extra["invisible_text_tokens"] = flat

    pdf_tokens = merge_tokens(data_tokens(seg) for _, seg in segments)
    adoc_tokens = merge_tokens(data_tokens(t) for t in adoc.texts)
    where: dict[tuple[str, str], tuple[int, str]] = {}
    for number, segment in segments:
        for category, counter in data_tokens(segment).items():
            for token in counter:
                where.setdefault((category, token), (number, segment))
    shown = 0
    allowed = merge_tokens([data_tokens(t) for _, t, _ in every] + [data_tokens(adoc.title_text)])
    mismatches = compare_tokens(pdf_tokens, adoc_tokens, allowed)
    for category, token, in_pdf, in_adoc in mismatches:
        page, segment = where.get((category, token), (None, ""))
        index = segment.find(token.replace(" ", "")[:4]) if segment else -1
        near = segment[max(index - 20, 0): index + len(token) + 20] if segment else ""
        report.add("DATA-TOKEN-MISMATCH", CHECK,
                   f"{category} {token!r}: {in_pdf} in the PDF, {in_adoc} in the AsciiDoc" + (f" (PDF: ...{near.strip()}...)" if near else ""),
                   page=page, before=token, needle=near if in_adoc else "")
        shown += 1
    report.extra["token_totals"] = {k: sum(v.values()) for k, v in pdf_tokens.items()}
    return report


def _status(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def report(results: dict[str, Any], args: argparse.Namespace) -> bool:
    ok = True
    text = results["text"]
    gate = text["content_recall"] >= args.min_content and text["order_recall"] >= args.min_order
    ok &= gate
    print(f"[{_status(gate)}] Text: {text['pdf_words']} PDF words, {text['adoc_words']} in AsciiDoc")
    print(
        f"       content recall {text['content_recall']:.1%} (gate {args.min_content:.1%}), "
        f"in-order recall {text['order_recall']:.1%} (gate {args.min_order:.1%}), "
        f"excess words {text['content_excess']:.1%}"
    )
    if text["in_cells"]["runs"]:
        cells = text["in_cells"]
        print(f"       {cells['words']} words of {cells['runs']} table continuations judged inside their own cell: "
              f"{cells['in_order']} in order")
    if text["missing"]:
        print("       most missing:", ", ".join(f"{w}×{n}" for w, n in text["missing"]))
    if text["extra"]:
        print("       most extra:  ", ", ".join(f"{w}×{n}" for w, n in text["extra"]))
    worst = sorted(
        (p for p in text["per_page"] if p["words"]),
        key=lambda p: p["in_order"] / p["words"],
    )[:5]
    print("       weakest pages:", ", ".join(
        f"p{p['page']} {p['in_order'] / p['words']:.0%}" for p in worst))

    if text["image_pages"]:
        pages = ", ".join(f"p{p} ({share:.0%})" for p, share in text["image_pages"].items())
        print(f"[WARN] Pictures cover part of {pages}")
        print("       Text inside pictures is not in the PDF text layer, so it cannot be checked here;")
        print("       compare those pages with the page image by hand; an OCR transcription lists the cells to")
        print("       check in its '// Check' comments, and shows as an AsciiDoc table with no tagged match.")

    tables = results["tables"]
    if "skipped" in tables:
        print(f"[SKIP] Tables: {tables['skipped']}")
    else:
        bad = [
            t for t in tables["tables"]
            if not t.get("tags_split") and (t["cell_recall"] < args.min_cells or t["shape_match"] < args.min_shape)
        ]
        gate = not bad
        ok &= gate
        print(
            f"[{_status(gate)}] Tables: {len(tables['tables'])} tagged in PDF, "
            f"{tables['adoc_tables']} in AsciiDoc, {len(bad)} differ"
        )
        if tables["orphan_adoc_tables"]:
            numbers = ", ".join(str(n + 1) for n in tables["orphan_adoc_tables"])
            print(f"       AsciiDoc tables with no tagged match (picture tables or untagged): {numbers}")
        split = [t for t in tables["tables"] if t.get("tags_split")]
        if split:
            print("       tagged with more columns than the page draws, judged by the Columns check instead: "
                  + ", ".join(f"#{t['table']:02d} p{t['page']}" for t in split))
        extra = [t for t in tables["tables"] if t["adoc_rows"] > t["pdf_rows"]]
        if extra:
            print("       rows beyond the tags (header cells the tags leave out): "
                  + ", ".join(f"#{t['table']:02d} +{t['adoc_rows'] - t['pdf_rows']}" for t in extra))
        for t in tables["tables"] if args.verbose else bad:
            print(
                f"       #{t['table']:02d} p{t['page']} '{t['first_cell']}': rows {t['pdf_rows']}→{t['adoc_rows']}, "
                f"cells {t['pdf_cells']}→{t['adoc_cells']}, recall {t['cell_recall']:.0%}, "
                f"row shape {t['shape_match']:.0%}, {t['adoc_tables']} AsciiDoc table(s), {t['spans']} spans"
            )

        banners = tables.get("banners")
        if banners and banners["total"]:
            lost = banners["missing"]
            gate = not lost
            ok &= gate
            print(f"[{_status(gate) if not banners['elsewhere'] or not gate else 'WARN'}] Banner rows: {banners['total']} rows of one "
                  f"cell in the PDF tables, {len(lost)} lost, {len(banners['elsewhere'])} found outside their table")
            for entry in (lost + banners["elsewhere"])[:6]:
                print(f"       {entry}")

    s = results["structure"]
    warn = []
    if s["headings_flat"]:
        warn.append(f"all {sum(s['heading_levels'].values())} headings are level {next(iter(s['heading_levels']))}")
    headings = sum(s["heading_levels"].values())
    pdf_items = s["pdf_list_items"]
    # The tags use LI for real list items and for numbered headings alike.
    if pdf_items is not None and (
        s["adoc_list_items"] + headings < 0.85 * pdf_items or s["adoc_list_items"] > 1.15 * pdf_items
    ):
        warn.append(
            f"list items {pdf_items} in PDF tags (numbered headings included) vs "
            f"{s['adoc_list_items']} list items + {headings} headings"
        )
    if s["pdf_italic_words"] and s["adoc_italic_words"] < 0.8 * s["pdf_italic_words"]:
        warn.append(f"italic words {s['pdf_italic_words']} in PDF vs {s['adoc_italic_words']}")
    if s["pdf_bold_words"] and s["adoc_bold_words"] < 0.8 * s["pdf_bold_words"]:
        warn.append(f"bold words {s['pdf_bold_words']} in PDF vs {s['adoc_bold_words']}")
    print(f"[{'WARN' if warn else 'PASS'}] Structure and emphasis" + (":" if warn else ""))
    for line in warn:
        print("       " + line)
    print(f"       heading levels {s['heading_levels']}, underlined words {s['adoc_underline_words']}, superscripts {s['adoc_superscripts']}")

    e = results["extras"]
    gate = not e["links_missing"]
    ok &= gate
    print(f"[{_status(gate)}] Links: {e['links_pdf']} distinct web or mail targets in the PDF, {e['links_adoc']} of them linked in the AsciiDoc")
    for url in e["links_missing"][:5]:
        print(f"       missing: {url}")
    gate = not e["blank_images"]
    ok &= gate
    short = e["picture_count_adoc"] < e["picture_count_pdf"]
    print(f"[{_status(gate) if not short or not gate else 'WARN'}] Pictures: {e['picture_count_pdf']} pictures and drawings in the PDF, "
          f"{e['picture_count_adoc']} pictures or OCR tables in the AsciiDoc")
    if e["blank_images"]:
        print("       blank picture files (nothing to see): " + ", ".join(e["blank_images"]))
    print(f"[{'WARN' if e['captions_untitled'] else 'PASS'}] Captions: {e['captions_pdf']} in the PDF"
          + (f", not block titles: {', '.join(e['captions_untitled'][:8])}" if e["captions_untitled"] else ", all block titles"))
    print(f"[{'WARN' if e['callouts_adoc'] < e['callouts_pdf'] else 'PASS'}] Callouts: {e['callouts_pdf']} bold Note/Important labels "
          f"in the PDF, {e['callouts_adoc']} admonitions in the AsciiDoc")

    c = results.get("columns")
    if c is not None:
        gate = not c["wrong"]
        ok &= gate
        print(f"[{_status(gate)}] Columns: {c['checked']} ruled tables matched to the AsciiDoc, {len(c['wrong'])} with a different number of columns"
              + (f" ({c['unmatched']} ruled tables not matched)" if c["unmatched"] else ""))
        for w in c["wrong"][:8]:
            print(f"       p{w['page']} '{w['first_cell']}': the page draws {w['pdf_columns']} columns, the AsciiDoc has {w['adoc_columns']}")

    r = results.get("rendering", {})
    if "skipped" in r:
        print(f"[SKIP] Rendering: {r['skipped']}")
    elif r:
        gate = not r["lost_runs"]
        ok &= gate
        print(f"[{_status(gate)}] Rendering: {r['words']} words Pandoc reads, {r['missing']} not on the Asciidoctor page, "
              f"{len(r['lost_runs'])} runs of three or more")
        for run in r["lost_runs"][:5]:
            print(f"       not rendered: {run}")

    data: DataReport = results["data"]
    totals = data.extra.get("token_totals", {})
    print(f"[{'CHECK' if data.needs_review else 'PASS'}] Data integrity: {sum(totals.values())} data tokens in the PDF "
          f"({', '.join(f'{n} {k}' for k, n in totals.items())}), {data.counts()[CHECK]} to review, "
          f"{data.counts()[FIXED]} corrected, {data.counts()[INFO]} noted")
    for line in data.banner(limit=40):
        print(line)

    if "appearance" in results:
        a = results["appearance"]
        gate = a["mean_score"] >= args.min_appearance and a["source_pages"] == a["rendered_pages"]
        ok &= gate
        print(
            f"[{_status(gate)}] Appearance: {a['source_pages']} source vs {a['rendered_pages']} rendered pages, "
            f"mean page correlation {a['mean_score']:.2f} (gate {args.min_appearance:.2f})"
        )
    return ok


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check how faithfully an AsciiDoc file represents its source PDF."
    )
    parser.add_argument("pdf", type=Path, help="Source PDF")
    parser.add_argument("adoc", type=Path, help="AsciiDoc converted from the PDF")
    parser.add_argument("--rendered", type=Path, help="PDF rendered from the AsciiDoc, for the appearance check")
    parser.add_argument("--diff-dir", type=Path, help="Write side-by-side page images here (with --rendered)")
    parser.add_argument("--json", type=Path, help="Also write the full results as JSON")
    parser.add_argument("--ignore", action="append", default=[], metavar="REGEX",
                        help="PDF text lines to treat as page furniture (repeatable)")
    parser.add_argument("--min-content", type=float, default=0.995, help="Text content recall gate")
    parser.add_argument("--min-order", type=float, default=0.99, help="Text in-order recall gate")
    parser.add_argument("--min-cells", type=float, default=0.99, help="Per-table cell recall gate")
    parser.add_argument("--min-shape", type=float, default=0.99, help="Per-table row-shape gate")
    parser.add_argument("--min-appearance", type=float, default=0.85, help="Mean page correlation gate")
    parser.add_argument("-v", "--verbose", action="store_true", help="List every table, not only failures")
    args = parser.parse_args(argv)

    try:
        pdf = PdfModel(args.pdf, args.ignore)
        adoc = AsciiDocModel(args.adoc)
        results: dict[str, Any] = {
            "text": check_text(pdf, adoc),
            "tables": check_tables(pdf, adoc),
            "structure": check_structure(pdf, adoc),
            "extras": check_extras(args.pdf, args.adoc, adoc),
            "rendering": check_rendering(args.adoc, adoc),
            "columns": check_columns(pdf, adoc),
            "data": check_data(pdf, adoc, args.adoc),
        }
        if args.rendered:
            results["appearance"] = check_appearance(args.pdf, args.rendered, args.diff_dir)
    except (OSError, RuntimeError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    pdf.close()
    passed = report(results, args)
    if args.json:
        args.json.write_text(json.dumps({**results, "data": results["data"].to_dict()}, indent=2, default=list),
                             encoding="utf-8")
    if not passed:
        return 1
    return results["data"].exit_code


if __name__ == "__main__":
    raise SystemExit(main())
