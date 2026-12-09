"""Extra facts about each character of a PDF page that pdfplumber does not report.

pdfplumber (through pdfminer) hands over the text of each glyph, its position and its font name. It leaves
out four things the data-integrity checks need, so importing this module teaches pdfplumber to report them
on every character dict (``page.chars``):

``cid``           the glyph code in the content stream (what ToUnicode was asked about);
``render_mode``   the text render mode (3 is invisible text, the hidden OCR layer of a scan);
``charspace_pt``  the character spacing (``Tc``) in points as drawn, which widens the gap between letters;
``clip``          the clip rectangle in force when the glyph was drawn, as offsets from the glyph's own
                  box (see ``clip_box``), or None when the glyph is not clipped;
``visible``       the share of the glyph's box inside that clip (1.0 when there is none);
``font_cmap``     "tounicode", "builtin" or "none": whether the font has a ToUnicode map, a built-in
                  encoding, or no way to map a glyph code to text;
``font_kind``     "cid" for a composite (Type0) font, else "simple".

pdfminer ignores clip paths altogether; a clip is tracked here with the page's graphics-state stack (``q`` and
``Q``) as the bounding box of the path the ``W`` operator names, which is exact for the rectangles word
processors use to cut a table cell's text. The patch only adds attributes: every value pdfplumber reported
before is unchanged.
"""

from __future__ import annotations

import math
from typing import Optional

import pdfplumber.page as _plumber_page
from pdfminer.pdfinterp import PDFPageInterpreter
from pdfminer.utils import apply_matrix_pt

_EXTRA_ATTRS = ("cid", "render_mode", "charspace_pt", "clip", "visible", "font_cmap", "font_kind")

Box = tuple  # (x0, y0, x1, y1) in pdfminer's device space (y up)


def _path_box(path: list, ctm: tuple) -> Optional[Box]:
    points = []
    for segment in path:
        values = segment[1:]
        for i in range(0, len(values) - 1, 2):
            points.append(apply_matrix_pt(ctm, (values[i], values[i + 1])))
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _intersect(a: Optional[Box], b: Box) -> Box:
    if a is None:
        return b
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


class _TraitInterpreter(PDFPageInterpreter):
    """pdfminer's interpreter, remembering the clip rectangle (pdfminer discards ``W``)."""

    _initial_clip: Optional[Box] = None

    def __init__(self, rsrcmgr, device):  # type: ignore[no-untyped-def]
        super().__init__(rsrcmgr, device)
        self._clip: Optional[Box] = None
        self._clips: list = []
        self._pending = False
        device._interpreter = self

    def init_state(self, ctm):  # type: ignore[no-untyped-def]
        super().init_state(ctm)
        self._clip = self._initial_clip
        self._clips = []
        self._pending = False

    def dup(self):  # type: ignore[no-untyped-def]
        other = super().dup()
        other._initial_clip = self._clip
        return other

    def do_Do(self, xobjid_arg):  # type: ignore[no-untyped-def]
        device, mine = self.device, self
        try:
            super().do_Do(xobjid_arg)
        finally:
            device._interpreter = mine

    def do_q(self):  # type: ignore[no-untyped-def]
        self._clips.append(self._clip)
        super().do_q()

    def do_Q(self):  # type: ignore[no-untyped-def]
        if self._clips:
            self._clip = self._clips.pop()
        super().do_Q()

    def do_W(self):  # type: ignore[no-untyped-def]
        self._pending = True

    def do_W_a(self):  # type: ignore[no-untyped-def]
        self._pending = True

    def _end_path(self) -> None:
        if self._pending:
            box = _path_box(self.curpath, self.ctm)
            if box is not None:
                self._clip = _intersect(self._clip, box)
            self._pending = False

    def do_n(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_n()

    def do_S(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_S()

    def do_f(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_f()

    def do_f_a(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_f_a()

    def do_B(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_B()

    def do_B_a(self):  # type: ignore[no-untyped-def]
        self._end_path()
        super().do_B_a()


def _font_facts(font) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    cid = type(font).__name__ == "PDFCIDFont"
    mapped = getattr(font, "unicode_map", None)
    if cid:
        cmap = "tounicode" if mapped is not None else "none"
    else:
        cmap = "tounicode" if mapped is not None else "builtin"
    return cmap, "cid" if cid else "simple"


_Base = getattr(_plumber_page, "PDFPageAggregatorWithMarkedContent", None)
#: False when pdfplumber's internals are not the ones this patch was written for (0.11.x): the characters then
#: carry no clip, render mode, glyph code or spacing, and the converter says so in its data-integrity report.
AVAILABLE = _Base is not None and hasattr(_plumber_page, "ALL_ATTRS") and hasattr(_plumber_page, "PDFPageInterpreter")

if AVAILABLE:

    class _TraitDevice(_plumber_page.PDFPageAggregatorWithMarkedContent):
        _interpreter: Optional[_TraitInterpreter] = None

        def render_string(self, textstate, seq, ncs, graphicstate):  # type: ignore[no-untyped-def]
            self._textstate = textstate
            super().render_string(textstate, seq, ncs, graphicstate)

        def render_char(self, matrix, font, fontsize, scaling, rise, cid, *args, **kwargs):  # type: ignore[no-untyped-def]
            adv = super().render_char(matrix, font, fontsize, scaling, rise, cid, *args, **kwargs)
            if not self.cur_item._objs:
                return adv
            item = self.cur_item._objs[-1]
            state = getattr(self, "_textstate", None)
            item.cid = cid
            item.render_mode = getattr(state, "render", 0) if state is not None else 0
            # Tc is in unscaled text space: the text matrix (font size included) maps it onto the page
            spacing = getattr(state, "charspace", 0) if state is not None else 0
            item.charspace_pt = spacing * scaling * math.hypot(matrix[0], matrix[1]) if spacing else 0.0
            item.font_cmap, item.font_kind = _font_facts(font)
            clip = self._interpreter._clip if self._interpreter is not None else None
            item.clip = None
            item.visible = 1.0
            if clip is not None and item.x1 > item.x0 and item.y1 > item.y0:
                area = (item.x1 - item.x0) * (item.y1 - item.y0)
                ix = max(0.0, min(item.x1, clip[2]) - max(item.x0, clip[0]))
                iy = max(0.0, min(item.y1, clip[3]) - max(item.y0, clip[1]))
                item.visible = (ix * iy) / area
                item.clip = (clip[0] - item.x0, clip[1] - item.y0, clip[2] - item.x0, clip[3] - item.y0)
            return adv


def install() -> None:
    """Make pdfplumber report the extra attributes (idempotent)."""
    if not AVAILABLE:
        return
    _plumber_page.ALL_ATTRS.update(_EXTRA_ATTRS)
    _plumber_page.PDFPageAggregatorWithMarkedContent = _TraitDevice  # type: ignore[misc]
    _plumber_page.PDFPageInterpreter = _TraitInterpreter  # type: ignore[misc]


install()


def clip_box(raw: dict) -> Optional[tuple[float, float, float, float]]:
    """The clip of a pdfplumber char dict as (x0, top, x1, bottom) in the page's own coordinates, or None."""
    clip = raw.get("clip")
    if not clip:
        return None
    return (raw["x0"] + clip[0], raw["bottom"] - clip[3], raw["x0"] + clip[2], raw["bottom"] - clip[1])
