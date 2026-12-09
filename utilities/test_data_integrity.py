"""Tests for the data-integrity checks (see data_integrity.py).

    utilities/.venv/bin/python -m unittest discover -s utilities -p "test_*.py"

Each defect found in real PDFs (a Symbol-font µ read as "m", private-use codes, an underlined "<", text clipped
under a table cell, a digit run broken by a wrap, character-spaced identifiers, a font with no text map) is rebuilt
here as a small PDF written by hand (no PDF library is installed to write one), converted, and the output checked:
corrected where the converter can correct, flagged with a DATA-CHECK where it cannot.
"""

from __future__ import annotations

import collections
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_fidelity as cf
import data_integrity as di
import document_to_asciidoc as d2a
import pdf_to_asciidoc as m

# --------------------------------------------------------------------------
# A minimal PDF writer
# --------------------------------------------------------------------------


class PdfBuilder:
    """Writes a PDF from content streams and fonts. Enough for text, rules and clips."""

    def __init__(self) -> None:
        self.objects: list[bytes] = []

    def add(self, body: str | bytes) -> int:
        self.objects.append(body.encode("latin-1") if isinstance(body, str) else body)
        return len(self.objects)

    def stream(self, data: bytes, extra: str = "") -> int:
        return self.add(f"<< /Length {len(data)} {extra} >>\nstream\n".encode() + data + b"\nendstream")

    def helvetica(self) -> int:
        return self.add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    def cid_font(self, base: str, to_unicode: dict[int, str] | None) -> int:
        """A Type0 font with Identity-H: glyph codes are two bytes; ``to_unicode`` maps them to text (or is None:
        no ToUnicode map at all)."""
        entries = ""
        if to_unicode is not None:
            lines = "\n".join(f"<{code:04X}> <{''.join(f'{ord(c):04X}' for c in text)}>" for code, text in to_unicode.items())
            cmap = (
                "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
                "/CMapName /Adobe-Identity-UCS def /CMapType 2 def\n"
                f"1 begincodespacerange <0000> <FFFF> endcodespacerange\n{len(to_unicode)} beginbfchar\n{lines}\nendbfchar\n"
                "endcmap CMapName currentdict /CMap defineresource pop end end"
            )
            entries = f"/ToUnicode {self.stream(cmap.encode())} 0 R"
        descriptor = self.add(
            f"<< /Type /FontDescriptor /FontName /{base} /Flags 4 /FontBBox [0 -200 1000 900] /ItalicAngle 0 "
            f"/Ascent 900 /Descent -200 /CapHeight 700 /StemV 80 >>")
        descendant = self.add(
            f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{base} /DW 600 /FontDescriptor {descriptor} 0 R "
            f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>")
        return self.add(
            f"<< /Type /Font /Subtype /Type0 /BaseFont /{base} /Encoding /Identity-H /DescendantFonts [{descendant} 0 R] {entries} >>")

    def build(self, pages: list[tuple[str, dict[str, int]]], size: tuple[int, int] = (612, 792)) -> bytes:
        """``pages``: (content stream text, {font resource name: font object number})."""
        page_numbers = []
        reserved = len(self.objects) + 1  # the page tree comes after the objects added so far
        tree = reserved
        self.objects.append(b"")  # placeholder for the page tree
        for content, fonts in pages:
            stream = self.stream(content.encode("latin-1"))
            resources = " ".join(f"/{name} {number} 0 R" for name, number in fonts.items())
            page_numbers.append(self.add(
                f"<< /Type /Page /Parent {tree} 0 R /MediaBox [0 0 {size[0]} {size[1]}] "
                f"/Resources << /Font << {resources} >> >> /Contents {stream} 0 R >>"))
        kids = " ".join(f"{n} 0 R" for n in page_numbers)
        self.objects[tree - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_numbers)} >>".encode()
        catalog = self.add(f"<< /Type /Catalog /Pages {tree} 0 R >>")
        out = io.BytesIO()
        out.write(b"%PDF-1.7\n")
        offsets = []
        for number, body in enumerate(self.objects, 1):
            offsets.append(out.tell())
            out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
        xref = out.tell()
        out.write(f"xref\n0 {len(self.objects) + 1}\n0000000000 65535 f \n".encode())
        for offset in offsets:
            out.write(f"{offset:010d} 00000 n \n".encode())
        out.write(f"trailer\n<< /Size {len(self.objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
        return out.getvalue()


def text_at(font: str, size: float, x: float, y: float, shown: str, spacing: float = 0.0) -> str:
    """One text object; ``shown`` is a PDF string operand: ``(abc)`` or ``<0050>``."""
    tc = f"{spacing} Tc " if spacing else ""
    return f"BT /{font} {size} Tf {tc}{x} {y} Td {shown} Tj ET\n"


def filler(font: str = "F1", top: float = 740.0, lines: int = 6) -> str:
    """Body text, so that a page looks like a document (and has the characters a layout reading wants)."""
    words = "The assay is intended for the quantitative measurement of analyte concentration in human samples"
    return "".join(text_at(font, 10, 72, top - 14 * i, f"({words}.)") for i in range(lines))


def convert_pdf(pdf: bytes, ocr: bool = False) -> tuple[str, di.DataReport]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sample.pdf"
        path.write_bytes(pdf)
        converter = m.TaggedPdfConverter(path, layout=True, ocr=ocr)
        adoc = converter.convert()
        return adoc, converter.report


def body(adoc: str) -> str:
    """The AsciiDoc without its comment lines (the DATA-CHECK comments quote what they flag)."""
    return "\n".join(line for line in adoc.split("\n") if not line.startswith("//"))


def codes(report: di.DataReport, severity: str | None = None) -> list[str]:
    return [f.code for f in report.sorted() if severity is None or f.severity == severity]


# --------------------------------------------------------------------------
# Cases 1-7: one synthetic PDF per defect found in the real documents
# --------------------------------------------------------------------------


class SymbolFonts(unittest.TestCase):
    """Cases 1 and 2: the text map of a symbol font names the Symbol code, or a private-use code, not the glyph."""

    def pdf(self, base: str, mapping: dict[int, str]) -> bytes:
        b = PdfBuilder()
        f1, sym = b.helvetica(), b.cid_font(base, mapping)
        content = filler()
        # "Sample volume 6 µL" and "(i.e. α = 5%)", the symbols written as glyphs 0x50 and 0x44 of the symbol font
        content += text_at("F1", 11, 72, 600, "(Sample volume 6 )") + text_at("S", 11, 160, 600, "<0050>") + text_at("F1", 11, 168, 600, "(L of plasma)")
        content += text_at("F1", 11, 72, 580, "(The LoB is the 95th percentile \\(i.e. )") + text_at("S", 11, 260, 580, "<0044>") + text_at("F1", 11, 268, 580, "( = 5%\\))")
        return b.build([(content, {"F1": f1, "S": sym})])

    def test_tounicode_that_names_the_symbol_code_is_decoded(self) -> None:
        # Case 1: SymbolMT's ToUnicode maps glyph 0x50 to "m" (the Symbol code of mu) and 0x44 to "a" (alpha)
        adoc, report = convert_pdf(self.pdf("SymbolMT", {0x50: "m", 0x44: "a"}))
        self.assertIn("6 µL of plasma", adoc)
        self.assertNotIn("6 mL", adoc)
        self.assertIn("i.e. α = 5%", adoc)
        fixed = [f for f in report.of(di.FIXED) if f.code == "SYMBOL-GLYPH-DECODED"]
        self.assertEqual(sorted((f.before, f.after) for f in fixed), [("a", "α"), ("m", "µ")])
        self.assertIn("SymbolMT", fixed[0].message)
        self.assertTrue(all(f.placed for f in fixed), "each correction is marked where it occurs")
        self.assertIn("// DATA-CHECK [fixed] SYMBOL-GLYPH-DECODED", adoc)
        self.assertIn("FONT-EXPOSURE", codes(report, di.INFO))  # the exposure is listed even though decoding succeeded
        self.assertFalse(report.needs_review, "a correction from the font's own encoding is confirmed, not a stop")

    def test_private_use_codes_are_decoded_never_written(self) -> None:
        # Case 2: Word's Symbol font maps glyphs to U+F000 + the Symbol code: U+F06D (mu), U+F061 (alpha)
        adoc, report = convert_pdf(self.pdf("Symbol", {0x50: "", 0x44: ""}))
        self.assertIn("6 µL of plasma", adoc)
        self.assertIn("i.e. α = 5%", adoc)
        self.assertEqual(di.scan_text(adoc), [], "no private-use character, U+FFFD or (cid:N) in the output")
        self.assertTrue(report.of(di.FIXED))

    def test_unknown_private_use_code_is_flagged_not_blank(self) -> None:
        adoc, report = convert_pdf(self.pdf("Symbol", {0x50: "", 0x44: ""}))
        self.assertIn("[U+F0FF]", adoc)  # visible, never silently empty
        self.assertIn("UNREADABLE-GLYPH", codes(report, di.CHECK))
        self.assertEqual(report.exit_code, di.EXIT_DATA_REVIEW)

    def test_a_correct_text_map_changes_nothing(self) -> None:
        adoc, report = convert_pdf(self.pdf("SymbolMT", {0x50: "µ", 0x44: "α"}))
        self.assertIn("6 µL", adoc)
        self.assertEqual(report.of(di.FIXED), [])

    def test_bullets_are_decoded_silently(self) -> None:
        text, changes = di.decode_glyph("", "Symbol")
        self.assertEqual((text, changes), ("•", [("bullet", "", "•")]))
        self.assertEqual(di.decode_glyph("", "Calibri")[0], "•")  # Word's own bullet, any font


class UnderlinedComparator(unittest.TestCase):
    """Case 3: "<" with a rule exactly its width under it: the author's way of writing "≤"."""

    def pdf(self, rule_width: float) -> bytes:
        b = PdfBuilder()
        f1 = b.helvetica()
        content = filler()
        content += text_at("F1", 12, 72, 600, "(total allowable error )") + text_at("F1", 12, 180, 600, "(<)")
        content += text_at("F1", 12, 187.008, 600, "( 19% for each assay)")
        content += f"180 598.2 {rule_width} 0.5 re f\n"
        return b.build([(content, {"F1": f1})])

    def test_underlined_less_than_is_flagged_and_kept_as_printed(self) -> None:
        adoc, report = convert_pdf(self.pdf(7.008))
        self.assertIn("error ++<++ 19%", adoc)  # the text layer says "<": kept, not converted
        self.assertNotIn("≤", body(adoc))
        self.assertNotIn("[.underline]##", adoc)  # and not an underline of nothing
        finding = next(f for f in report.sorted() if f.code == "UNDERLINED-COMPARATOR")
        self.assertEqual((finding.severity, finding.after), (di.CHECK, "≤"))
        self.assertTrue(finding.placed)
        self.assertIn("// DATA-CHECK [check] UNDERLINED-COMPARATOR", adoc)

    def test_a_long_rule_is_not_an_underlined_sign(self) -> None:
        adoc, report = convert_pdf(self.pdf(80.0))  # a table border or a rule under a whole heading
        self.assertNotIn("UNDERLINED-COMPARATOR", codes(report))

    def test_the_gate_finds_it_by_its_own_code(self) -> None:
        import pdfplumber

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.pdf"
            path.write_bytes(self.pdf(7.008))
            with pdfplumber.open(str(path)) as pdf:
                found = cf._underlined_comparators(pdf.pages[0], 1)
        self.assertEqual([(n, sign) for n, sign, _ in found], [(1, "<")])


class ClippedText(unittest.TestCase):
    """Case 4: a cell's last wrapped line is drawn under a clip equal to the cell: invisible, but in the text layer
    just above the line of the cell below. It must not be merged into that line."""

    def pdf(self) -> bytes:
        b = PdfBuilder()
        f1 = b.helvetica()
        content = "0.5 w\n"
        for x0, x1 in ((72, 200), (200, 400)):
            for y0, y1 in ((660, 700), (620, 660)):
                content += f"{x0} {y0} {x1 - x0} {y1 - y0} re S\n"
        content += text_at("F1", 11, 76, 680, "(Intended Use)") + text_at("F1", 11, 204, 680, "(for serum or)")
        content += text_at("F1", 11, 76, 640, "(Range)")
        # the cell's last line, below its bottom edge and clipped to the cell
        content += "q 200 660 200 40 re W n\n" + text_at("F1", 11, 204, 650, "(plasma.)") + "Q\n"
        content += text_at("F1", 11, 204, 640, "(3.0-20.0 ug/mL)")
        return b.build([(content + filler(top=760, lines=2), {"F1": f1})])

    def test_clipped_text_is_not_interleaved_with_the_cell_below(self) -> None:
        adoc, report = convert_pdf(self.pdf())
        self.assertIn("3.0-20.0 ug/mL", adoc)
        self.assertNotIn("p3.l0", adoc)
        self.assertNotIn("plasma", body(adoc))  # left out: it is not visible on the page
        finding = next(f for f in report.sorted() if f.code == "HIDDEN-TEXT-DROPPED")
        self.assertEqual((finding.severity, finding.before), (di.CHECK, "plasma."))
        self.assertIn("// DATA-CHECK [check] HIDDEN-TEXT-DROPPED", adoc)
        self.assertEqual(adoc.count("|==="), 2, "one table")
        # a comment inside a table would become cell text: it stands above the table
        lines = adoc.split("\n")
        start = lines.index("|===")
        self.assertTrue(any(line.startswith("// DATA-CHECK [check] HIDDEN") for line in lines[:start]))

    def test_the_clip_is_read_from_the_content_stream(self) -> None:
        import pdfplumber

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.pdf"
            path.write_bytes(self.pdf())
            with pdfplumber.open(str(path)) as pdf:
                chars = [c for c in pdf.pages[0].chars if c["text"].strip()]
        hidden = "".join(c["text"] for c in chars if c["visible"] < 0.5)
        self.assertEqual(hidden, "plasma.")
        self.assertTrue(all(c["visible"] == 1.0 for c in chars if c["text"] not in "plasma."))


class WrappedDigits(unittest.TestCase):
    """Case 5: a digit run too long for its cell wraps; the PDF wrote no space glyph there."""

    def pdf(self, first: str, second: str, wide: bool = True) -> bytes:
        b = PdfBuilder()
        f1 = b.helvetica()
        content = "0.5 w\n"
        for x0, x1 in ((72, 160), (160, 250 if wide else 400)):
            content += f"{x0} 640 {x1 - x0} 60 re S\n"
        content += text_at("F1", 9, 76, 680, "(Package DI)")
        content += f"BT /F1 10 Tf 164 685 Td ({first}) Tj 0 -12 Td ({second}) Tj ET\n"
        return b.build([(content + filler(top=760, lines=2), {"F1": f1})])

    def test_identifier_wrapped_in_a_cell_is_joined_without_a_space(self) -> None:
        adoc, report = convert_pdf(self.pdf("2075875000284", "6"))
        self.assertIn("20758750002846", adoc)
        self.assertNotIn("2075875000284 6", adoc)
        fixed = next(f for f in report.of(di.FIXED) if f.code == "WRAP-JOIN")
        self.assertEqual((fixed.before, fixed.after), ("2075875000284 6", "20758750002846"))
        self.assertTrue(fixed.placed)

    def test_the_gate_expects_the_same_identifier(self) -> None:
        segments = self.segments(self.pdf("2075875000284", "6"))
        self.assertIn("20758750002846", cf.data_tokens("\n".join(segments))["identifier"])

    @staticmethod
    def segments(pdf: bytes) -> list[str]:
        import pdfplumber

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.pdf"
            path.write_bytes(pdf)
            with pdfplumber.open(str(path)) as doc:
                chars = doc.pages[0].chars
                for i, c in enumerate(chars):
                    c["seq"] = i
                return [t for t, _ in cf._pdf_segments(chars)]

    def test_short_wraps_are_not_joined(self) -> None:
        adoc, _ = convert_pdf(self.pdf("12345", "6"))
        self.assertIn("12345 6", adoc)


class WrapJoinUnit(unittest.TestCase):
    """join_units on lines built in memory: which wraps are joined, which are flagged, which are left alone."""

    @staticmethod
    def line(text: str, x: float, top: float, seq: int) -> m.Line:
        chars, at = [], x
        for i, ch in enumerate(text):
            chars.append(m.Ch(ch, at, at + 5, top, top + 10, 10, False, False, None, 1, seq=seq + i))
            at += 5
        return m.Line(chars, top, top + 10, x, at, 10, top + 10, None, 1)

    def join(self, first: str, second: str, x2: float = 10.0, seq2: int | None = None) -> tuple[str, di.DataReport]:
        report = di.DataReport()
        m._report = report
        try:
            lines = [self.line(first, 10, 0, 0), self.line(second, x2, 12, len(first) if seq2 is None else seq2)]
            return m.plain(m.join_units(lines)), report
        finally:
            m._report = None

    def test_stream_adjacent_aligned_long_run_is_joined(self) -> None:
        text, report = self.join("2075875000284", "6")
        self.assertEqual(text, "20758750002846")
        self.assertEqual(codes(report), ["WRAP-JOIN"])

    def test_a_space_glyph_between_them_means_two_numbers(self) -> None:
        text, report = self.join("2075875000284", "6", seq2=14)  # a character (a space) lies between in the stream
        self.assertEqual(text, "2075875000284 6")
        self.assertEqual(codes(report), [])

    def test_a_column_of_numbers_one_to_a_line_is_not_a_wrap(self) -> None:
        text, report = self.join("2", "106")  # the first line is not the full one
        self.assertEqual(text, "2 106")
        self.assertEqual(codes(report), [])

    def test_a_medium_run_that_wraps_is_flagged_and_kept_apart(self) -> None:
        text, report = self.join("1234567", "89")
        self.assertEqual(text, "1234567 89")
        self.assertEqual(codes(report, di.CHECK), ["WRAP-DIGITS"])

    def test_not_aligned_is_not_joined(self) -> None:
        text, report = self.join("2075875000284", "6", x2=40.0)
        self.assertEqual(text, "2075875000284 6")


class CharacterSpacing(unittest.TestCase):
    """Case 6: character spacing (Tc) puts a gap between letters as wide as the converter's space threshold."""

    def pdf(self) -> bytes:
        b = PdfBuilder()
        f1 = b.helvetica()
        content = filler() + text_at("F1", 7, 72, 500, "(Doc ID# 04017.03.01 Silver Spring)", spacing=1.4)
        return b.build([(content, {"F1": f1})])

    def test_spaced_letters_are_not_split(self) -> None:
        adoc, report = convert_pdf(self.pdf())
        self.assertIn("Doc ID", adoc)
        self.assertIn("04017.03.01", adoc)
        self.assertNotIn("0 4 0", adoc)
        self.assertNotIn("D o c", adoc)
        self.assertIn("Silver Spring", adoc)  # real spaces are still spaces
        self.assertEqual(report.of(di.CHECK), [])

    def test_the_spacing_is_reported_in_points(self) -> None:
        import pdfplumber

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.pdf"
            path.write_bytes(self.pdf())
            with pdfplumber.open(str(path)) as pdf:
                spaced = [c for c in pdf.pages[0].chars if c["size"] == 7]
        self.assertAlmostEqual(spaced[1]["charspace_pt"], 1.4, places=3)


class FontWithoutTextMap(unittest.TestCase):
    """Case 7: a Type0 font with no ToUnicode map: its glyphs can only be named by code."""

    def pdf(self) -> bytes:
        b = PdfBuilder()
        f1, cid = b.helvetica(), b.cid_font("MinionPro-Regular", None)
        content = filler() + text_at("F1", 11, 72, 600, "(Prepared by )") + text_at("C", 11, 140, 600, "<004700500053>")
        content += text_at("F1", 11, 170, 600, "( Courtney H. Lias)")
        return b.build([(content, {"F1": f1, "C": cid})])

    def test_cid_text_is_flagged_where_it_stands(self) -> None:
        adoc, report = convert_pdf(self.pdf())
        self.assertIn("(cid:71)(cid:80)(cid:83)", adoc)
        self.assertIn("CID-GLYPH", codes(report, di.CHECK))
        finding = next(f for f in report.sorted() if f.code == "CID-GLYPH")
        self.assertTrue(finding.placed)
        self.assertIn("// DATA-CHECK [check] CID-GLYPH p1", adoc)
        self.assertEqual(report.exit_code, di.EXIT_DATA_REVIEW)

    def test_the_tokenizer_blind_spot_is_closed(self) -> None:
        # the gate's word tokenizer ignores "(cid:71)" punctuation, so a word-level comparison passes without it
        self.assertEqual(cf.tokens("for (cid:71)(cid:80)(cid:83) x"), ["for", "cid", "71", "cid", "80", "cid", "83", "x"])
        self.assertEqual([c for c, _, _ in di.scan_text("for (cid:71)(cid:80) x")], ["CID-GLYPH", "CID-GLYPH"])


# --------------------------------------------------------------------------
# The checks themselves
# --------------------------------------------------------------------------


class ScanText(unittest.TestCase):
    def kinds(self, text: str) -> list[str]:
        return [c for c, _, _ in di.scan_text(text)]

    def test_private_use_replacement_and_cid_are_caught(self) -> None:
        self.assertEqual(self.kinds("6 L"), ["PRIVATE-USE-CHAR"])
        self.assertEqual(self.kinds("i.e. � = 5%"), ["REPLACEMENT-CHAR"])
        self.assertEqual(self.kinds("(cid:71)(cid:80)"), ["CID-GLYPH", "CID-GLYPH"])
        self.assertEqual(self.kinds("bell \x07"), ["CONTROL-CHAR"])
        self.assertEqual(self.kinds("a \U000f0001 b"), ["PRIVATE-USE-CHAR"])  # the supplementary private-use planes too

    def test_the_old_circular_blind_spot(self) -> None:
        # the word tokenizer drops private-use characters, so text with a lost µ tokenizes like the PDF's own
        self.assertEqual(cf.tokens("6 L of sample"), cf.tokens("6 L of sample"))
        self.assertEqual(self.kinds("6 L of sample"), ["PRIVATE-USE-CHAR"])

    def test_broken_identifiers_are_caught(self) -> None:
        self.assertEqual(self.kinds("Package DI 2075875000284 6 in a case"), ["DIGIT-RUN-SPLIT"])
        self.assertEqual(self.kinds("510(k) number K0013 10 for the kit"), ["IDENTIFIER-SPLIT"])
        self.assertEqual(self.kinds("Doc ID 04017.03 .01"), ["DECIMAL-SPLIT"])
        self.assertEqual(self.kinds("a value of 1O0 mg"), ["LETTER-IN-NUMBER"])

    def test_ordinary_text_is_not_flagged(self) -> None:
        for text in ("O2 saturation", "K182063 and 20758750002846 are numbers", "Rows 12 34 in the table",
                     "see Table 2. 10 patients", "3.0 - 20.0 mg/dL", "I1 level", "// (cid:71) in a comment",
                     "|Sample volume 3+|6 µL 3+|Same", "2+^|Range |3.0 2+|Same", "x .2+|Dipyrone 18.0 .2+|3X IV"):
            self.assertEqual(self.kinds(text), [], text)


class DataTokens(unittest.TestCase):
    def test_units_comparators_numbers_identifiers(self) -> None:
        t = di.data_tokens("Volume 6 µL and 10 mL; error ≤ 19% (<1.4 µg/mL); K182063, DI 20758750002846, 3.0–20.0, 1,500")
        self.assertEqual(sorted(t["quantity"]), sorted(["10mL", "19%", "1.4μg/mL", "6μL"]))
        self.assertEqual(sorted(t["comparator"]), ["<1.4", "≤19"])
        self.assertEqual(sorted(t["identifier"]), ["20758750002846", "K182063"])
        self.assertIn("20758750002846", t["number"])
        self.assertIn("1,500", t["number"])

    def test_micro_sign_and_greek_mu_are_the_same_unit(self) -> None:
        self.assertEqual(di.data_tokens("6 µL")["quantity"], di.data_tokens("6 μL")["quantity"])

    def test_m_for_mu_is_a_disagreement_the_word_tokens_would_miss(self) -> None:
        pdf = di.data_tokens("Sample volume 6 µL")  # what the symbol font really holds
        adoc = di.data_tokens("Sample volume 6 mL")  # what every extractor reads from the wrong text map
        self.assertEqual(sorted(di.compare_tokens(pdf, adoc)), [("quantity", "6mL", 0, 1), ("quantity", "6μL", 1, 0)])
        # and the word-level text check, reading both sides alike, cannot tell: 'ml' vs 'μl' differ by one letter
        # in a gate that tolerates 0.5% of 6,000 words
        self.assertLess(1, 0.005 * 6000)

    def test_comparator_changes_are_disagreements(self) -> None:
        d = di.compare_tokens(di.data_tokens("error ≤ 19%"), di.data_tokens("error < 19%"))
        self.assertEqual({(c, t) for c, t, _, _ in d}, {("comparator", "≤19"), ("comparator", "<19")})

    def test_multisets_count(self) -> None:
        d = di.compare_tokens(di.data_tokens("1.5 and 1.5"), di.data_tokens("1.5"))
        self.assertEqual(d, [("number", "1.5", 2, 1)])

    def test_the_allowed_upper_bound_tolerates_a_title_made_of_furniture(self) -> None:
        core = di.data_tokens("510(k) 12345.6")
        upper = di.merge_tokens([core, di.data_tokens("510(k)")])
        adoc = di.data_tokens("510(k) 510(k) 12345.6")
        self.assertEqual(di.compare_tokens(core, adoc), [("number", "510", 1, 2)])
        self.assertEqual(di.compare_tokens(core, adoc, upper), [])


class Report(unittest.TestCase):
    def report(self) -> di.DataReport:
        report = di.DataReport("x.pdf")
        report.add("SYMBOL-GLYPH-DECODED", di.FIXED, "m is µ", page=4, before="m", after="µ", needle="6 µL")
        report.add("UNDERLINED-COMPARATOR", di.CHECK, "a < is underlined", page=15, needle="error < 19%")
        report.add("FONT-EXPOSURE", di.INFO, "symbol font used")
        return report

    def test_exit_status_and_counts(self) -> None:
        report = self.report()
        self.assertEqual(report.counts(), {"check": 1, "fixed": 1, "info": 1})
        self.assertEqual(report.exit_code, di.EXIT_DATA_REVIEW)
        fixed_only = di.DataReport()
        fixed_only.add("X", di.FIXED, "corrected")
        self.assertEqual(fixed_only.exit_code, 0)
        self.assertEqual(di.DataReport().banner(), [])

    def test_the_banner_tells_the_assistant_to_stop_and_ask(self) -> None:
        text = "\n".join(self.report().banner())
        self.assertIn("1 item(s) need review, 1 corrected automatically", text)
        self.assertIn("STOP", text)
        self.assertIn("AskUserQuestion", text)
        self.assertIn("do not place topics", text.replace("Do not choose for the user and do not place topics", "do not place topics"))
        quiet = di.DataReport()
        quiet.add("X", di.FIXED, "corrected")
        self.assertNotIn("STOP", "\n".join(quiet.banner()))

    def test_comments_go_next_to_the_item_and_above_a_table(self) -> None:
        adoc = "= T\n:toc:\n\nSome error < 19% here.\n\n[cols=\"1,1\"]\n|===\n|Sample volume |6 µL\n|===\n"
        out = self.report().annotate(adoc)
        lines = out.split("\n")
        self.assertEqual(lines[0], "= T")
        self.assertEqual(lines[1], ":toc:")
        self.assertTrue(lines[2].startswith("// ====="), "the summary sits under the document header")
        i = lines.index("Some error < 19% here.")
        self.assertTrue(lines[i - 1].startswith("// DATA-CHECK [check] UNDERLINED-COMPARATOR p15"))
        table = lines.index('[cols="1,1"]')
        self.assertTrue(lines[table - 1].startswith("// DATA-CHECK [fixed] SYMBOL-GLYPH-DECODED p4"))
        self.assertEqual(lines[table + 1], "|===")  # nothing inserted inside the table

    def test_a_comment_never_splits_a_list(self) -> None:
        # a line comment between two items starts a new list in AsciiDoc: the comment goes above the whole list
        adoc = ("= T\n\nIntro.\n\n. First item\n+\n[cols=\"1,1\"]\n|===\n|a\n\n|b\n|===\n\n"
                ". Second item with 6 µL in it\n. Third item\n\nAfter.\n")
        out = self.report().annotate(adoc)
        lines = out.split("\n")
        comment = next(i for i, line in enumerate(lines) if line.startswith("// DATA-CHECK [fixed]"))
        self.assertEqual(lines[comment + 1], ". First item")
        self.assertEqual(lines[comment - 1], "")
        if shutil.which("asciidoctor"):
            html = subprocess.run(["asciidoctor", "-s", "-o", "-", "-"], input=out, capture_output=True, text=True).stdout
            self.assertEqual(html.count('<div class="olist arabic">'), 1)

    def test_a_comment_goes_above_the_attribute_lines_of_its_block(self) -> None:
        adoc = "= T\n\n[.text-center]\nA value of 6 µL here.\n\n.Table 1. Title\n[cols=\"1\"]\n|===\n|x\n|===\n"
        lines = self.report().annotate(adoc).split("\n")
        i = next(i for i, line in enumerate(lines) if line.startswith("// DATA-CHECK [fixed]"))
        self.assertEqual(lines[i + 1], "[.text-center]")

    def test_unplaced_items_are_listed_in_the_header(self) -> None:
        report = di.DataReport()
        report.add("SCAN-OCR-LAYER", di.CHECK, "a scan")
        out = report.annotate("= T\n\nText\n")
        self.assertIn("// DATA-CHECK [check] SCAN-OCR-LAYER a scan", out)
        self.assertIn("AI ASSISTANT: STOP", out)

    def test_sidecar_is_machine_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.data-report.json"
            self.report().write(path)
            data = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(data["needs_review"])
        self.assertEqual([f["severity"] for f in data["findings"]], ["check", "fixed", "info"])
        self.assertIn("AskUserQuestion", data["instruction"])

    def test_corrections_that_never_reach_the_output_are_forgotten(self) -> None:
        report = self.report()
        report.drop_unseen("nothing relevant here, but a check: error < 19%")
        self.assertEqual(codes(report), ["UNDERLINED-COMPARATOR", "FONT-EXPOSURE"])

    def test_repeating_an_item_counts_once_when_asked(self) -> None:
        report = di.DataReport()
        for _ in range(3):
            report.add("X", di.CHECK, "same", once=True)
        report.add("Y", di.CHECK, "same")
        report.add("Y", di.CHECK, "same")
        self.assertEqual({f.code: f.count for f in report.findings}, {"X": 1, "Y": 2})


class DecodeGlyph(unittest.TestCase):
    def test_symbol_letters_become_symbols(self) -> None:
        for text, font, expect in (("m", "IQQYOZ+SymbolMT", "µ"), ("a", "Symbol", "α"), ("b", "SymbolMT", "β"),
                                   ("D", "Symbol", "Δ"), ("", "Symbol", "≤"), ("", "Symbol", "≥"),
                                   ("", "Symbol", "±"), ("", "Symbol", "µ")):
            self.assertEqual(di.decode_glyph(text, font)[0], expect, (text, font))

    def test_other_fonts_are_untouched(self) -> None:
        for text in ("m", "a", "µ", "α", "≤", "<"):
            self.assertEqual(di.decode_glyph(text, "Times New Roman"), (text, []))
        self.assertEqual(di.decode_glyph("5", "SymbolMT")[0], "5")  # digits and punctuation are the same in Symbol
        self.assertEqual(di.decode_glyph("(", "SymbolMT")[0], "(")

    def test_unknown_private_use_and_replacement_get_a_visible_placeholder(self) -> None:
        self.assertEqual(di.decode_glyph("", "Calibri")[0], "[U+E000]")
        self.assertEqual(di.decode_glyph("�", "Calibri")[0], "[U+FFFD]")

    def test_cid_text_is_left_for_a_person(self) -> None:
        self.assertEqual(di.decode_glyph("(cid:71)", "MinionPro"), ("(cid:71)", []))

    def test_micro_sign_is_what_the_corpus_uses(self) -> None:
        self.assertEqual(di.SYMBOL[0x6D], "µ")
        self.assertEqual(di.decode_private_use("6 L "), "6 µL •")


# --------------------------------------------------------------------------
# Scan with a hidden OCR layer
# --------------------------------------------------------------------------


class ScanLayer(unittest.TestCase):
    def pdf(self) -> bytes:
        b = PdfBuilder()
        f1 = b.helvetica()
        body = "".join(f"BT /F1 10 Tf 3 Tr 72 {700 - 14 * i} Td (Kit 1 K0013 10 contains 1800 mg/day of analyte number {i} here and more text.) Tj ET\n"
                       for i in range(8))
        return b.build([(body, {"F1": f1})])

    def test_invisible_text_layer_is_reported_as_unverified(self) -> None:
        adoc, report = convert_pdf(self.pdf())
        scan = next(f for f in report.sorted() if f.code == "SCAN-OCR-LAYER")
        self.assertEqual(scan.severity, di.CHECK)
        self.assertIn("UNVERIFIED", scan.message)
        self.assertIn("1800mg/day", scan.message)
        self.assertIn("IDENTIFIER-SPLIT", codes(report, di.CHECK))  # K0013 10: a stray space inside an identifier
        self.assertIn("// DATA-CHECK [check] SCAN-OCR-LAYER", adoc)
        tokens = report.extra["invisible_text_tokens"][1]
        self.assertIn("1800mg/day", tokens["quantity"])


class OcrTable(unittest.TestCase):
    """A table read by OCR from a picture is flagged where it is written (the gate cannot verify it)."""

    class Table:
        cells = ["a", "b"]
        engines = ["rapid", "tesseract"]
        above: list[str] = []
        below: list[str] = []

        def to_asciidoc(self, escape, width):  # type: ignore[no-untyped-def]
            return "|===\n|1.5 mg/dL |2\n|==="

        def review_lines(self):  # type: ignore[no-untyped-def]
            return ["p1 r1 c1 '1.5': no majority"]

    class Reader:
        errors: list[str] = []

        def read(self, path, vocabulary):  # type: ignore[no-untyped-def]
            return OcrTable.Table()

    def test_ocr_table_is_always_a_check_item(self) -> None:
        b = PdfBuilder()
        f1 = b.helvetica()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.pdf"
            path.write_bytes(b.build([(filler(), {"F1": f1})]))
            converter = m.TaggedPdfConverter(path, layout=True, ocr=True, images_dir=Path(tmp) / "images")
            converter._reader, converter._reader_tried = self.Reader(), True
            parts = converter._transcribe(m.Block(kind="image", page=3), "images/p3.png", 80)
            converter.close()
        self.assertIn("// DATA-CHECK [check] OCR-TABLE p3", parts[0])
        finding = next(f for f in converter.report.findings if f.code == "OCR-TABLE")
        self.assertEqual((finding.severity, finding.inline), (di.CHECK, True))
        self.assertIn("UNVERIFIED", finding.message)
        self.assertTrue(converter.report.needs_review)


# --------------------------------------------------------------------------
# The command line and the gate, end to end
# --------------------------------------------------------------------------


class CommandLine(unittest.TestCase):
    def run_cli(self, pdf: bytes) -> tuple[int, str, Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        source = tmp / "sample.pdf"
        source.write_bytes(pdf)
        out = tmp / "sample.adoc"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            status = d2a.main([str(source), "-o", str(out), "--no-ocr", "--no-images", "--engine", "layout"])
        return status, buffer.getvalue(), out, source

    def test_findings_give_status_3_a_sidecar_and_a_console_block(self) -> None:
        status, console, out, _ = self.run_cli(SymbolFonts().pdf("SymbolMT", {0x50: "m", 0x44: "a"}) if False else UnderlinedComparator().pdf(7.008))
        self.assertEqual(status, di.EXIT_DATA_REVIEW)
        self.assertTrue(out.exists(), "the output is written even when there are findings")
        sidecar = out.with_suffix(di.REPORT_SUFFIX)
        self.assertTrue(sidecar.exists())
        self.assertIn("DATA-INTEGRITY: 1 item(s) need review", console)
        self.assertIn("AI ASSISTANT: STOP", console)
        self.assertEqual(json.loads(sidecar.read_text(encoding="utf-8"))["findings"][0]["code"], "UNDERLINED-COMPARATOR")

    def test_corrections_alone_exit_0_but_are_reported(self) -> None:
        status, console, out, _ = self.run_cli(SymbolFonts().pdf("SymbolMT", {0x50: "m", 0x44: "a"}))
        self.assertEqual(status, 0)
        self.assertIn("corrected automatically", console)
        self.assertIn("µL", out.read_text(encoding="utf-8"))

    def test_a_clean_conversion_has_no_report_and_removes_a_stale_one(self) -> None:
        pdf = PdfBuilder()
        f1 = pdf.helvetica()
        clean = pdf.build([(filler(), {"F1": f1})])
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "sample.pdf").write_bytes(clean)
        stale = tmp / ("sample" + di.REPORT_SUFFIX)
        stale.write_text("{}")
        with contextlib.redirect_stdout(io.StringIO()) as console, contextlib.redirect_stderr(io.StringIO()):
            status = d2a.main([str(tmp / "sample.pdf"), "-o", str(tmp / "sample.adoc"), "--no-ocr", "--no-images"])
        self.assertEqual(status, 0)
        self.assertFalse(stale.exists())
        self.assertNotIn("DATA-INTEGRITY", console.getvalue())


@unittest.skipUnless(shutil.which("pandoc"), "pandoc not installed")
class Gate(unittest.TestCase):
    def check(self, pdf: bytes, adoc: str) -> di.DataReport:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "x.pdf").write_bytes(pdf)
        (tmp / "x.adoc").write_text(adoc, encoding="utf-8")
        pdf_model = cf.PdfModel(tmp / "x.pdf", [])
        try:
            return cf.check_data(pdf_model, cf.AsciiDocModel(tmp / "x.adoc"), tmp / "x.adoc")
        finally:
            pdf_model.close()

    def test_a_faithful_conversion_has_no_data_findings(self) -> None:
        pdf = SymbolFonts().pdf("SymbolMT", {0x50: "m", 0x44: "a"})
        adoc, _ = convert_pdf(pdf)
        report = self.check(pdf, adoc)
        self.assertEqual([f for f in report.of(di.CHECK) if f.code != "DATA-CHECK-COMMENTS"], [])
        self.assertIn("FONT-EXPOSURE", codes(report, di.INFO))

    def test_the_gate_catches_m_for_mu_even_though_the_text_gate_cannot(self) -> None:
        pdf = SymbolFonts().pdf("SymbolMT", {0x50: "m", 0x44: "a"})
        wrong = "= T\n\nSample volume 6 mL of plasma\n\nThe LoB is the 95th percentile (i.e. a = 5%)\n"
        report = self.check(pdf, wrong)
        mismatches = [f for f in report.of(di.CHECK) if f.code == "DATA-TOKEN-MISMATCH"]
        self.assertTrue(any("'6μL'" in f.message for f in mismatches), [f.message for f in mismatches])
        self.assertTrue(any("'6mL'" in f.message for f in mismatches))

    def test_the_gate_flags_private_use_cid_and_broken_identifiers_in_the_output(self) -> None:
        pdf = WrappedDigits().pdf("2075875000284", "6")
        report = self.check(pdf, "= T\n\nPackage DI 2075875000284 6 and 6 L and (cid:1)\n")
        self.assertTrue({"DIGIT-RUN-SPLIT", "PRIVATE-USE-CHAR", "CID-GLYPH", "DATA-TOKEN-MISMATCH"} <= set(codes(report, di.CHECK)))

    def test_the_gate_reports_the_symbol_font_and_the_missing_text_map(self) -> None:
        report = self.check(FontWithoutTextMap().pdf(), "= T\n\nPrepared by (cid:71)(cid:80)(cid:83) Courtney H. Lias\n")
        self.assertIn("FONT-NO-TEXT-MAP", codes(report, di.CHECK))
        self.assertIn("CID-GLYPH", codes(report, di.CHECK))

    def test_the_gate_reports_clipped_text_and_underlined_signs(self) -> None:
        self.assertIn("HIDDEN-TEXT", codes(self.check(ClippedText().pdf(), "= T\n\nx\n"), di.CHECK))
        self.assertIn("UNDERLINED-COMPARATOR", codes(self.check(UnderlinedComparator().pdf(7.008), "= T\n\nx\n"), di.CHECK))

    def test_the_gate_reports_a_scan_once(self) -> None:
        report = self.check(ScanLayer().pdf(), "= T\n\nKit 1 K0013 10 contains 1800 mg/day\n")
        self.assertEqual(codes(report, di.CHECK).count("SCAN-OCR-LAYER"), 1)

    def test_remaining_converter_flags_keep_the_gate_open(self) -> None:
        pdf = UnderlinedComparator().pdf(7.008)
        adoc, _ = convert_pdf(pdf)
        report = self.check(pdf, adoc)
        self.assertIn("DATA-CHECK-COMMENTS", codes(report, di.CHECK))
        cleaned = "\n".join(line for line in adoc.split("\n") if not line.startswith("// DATA-CHECK"))
        self.assertNotIn("DATA-CHECK-COMMENTS", codes(self.check(pdf, cleaned), di.CHECK))


if __name__ == "__main__":
    unittest.main()
