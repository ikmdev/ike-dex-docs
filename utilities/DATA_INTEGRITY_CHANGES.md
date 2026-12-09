# Data-integrity changes to the converter — executive summary

**Uncommitted, on `main`.** New: `data_integrity.py`, `pdf_char_traits.py`, `test_data_integrity.py`. Edited: `pdf_to_asciidoc.py`,
`document_to_asciidoc.py` (notes for AI assistants at the top), `check_fidelity.py`, `utilities/README.md` ("Data integrity"),
this repo's `README.md` step 2 and `.claude/skills/ingest-document/SKILL.md` (one bullet). `ike-dex-source` was not touched.

## The decision in one paragraph
The converter now **fixes what the PDF itself lets it fix, and flags everything else; it never fails on data.** Every
finding is a `// DATA-CHECK` comment next to the item (above the table or list for an item inside one: a comment there would
become cell text or split the list), a sidecar `<out>.data-report.json`, a console block, and a `check_fidelity.py` section, ending
in an instruction to the AI assistant to **stop, list the items, and ask the user (AskUserQuestion) before placing topics**.

## What is fixed automatically (each recorded as `fixed`, with page and context, so it can be confirmed)
| Case | Rule and why |
| --- | --- |
| 1, 2 Symbol-font glyphs | Keyed on the font name (`Symbol*`): an ASCII letter (`m`, `a`) or Word's `U+F0xx` is the Symbol-encoding code, mapped through Adobe's Symbol table (µ α β Δ ≤ ≥ ± ...). **µ is U+00B5**: the corpus uses it 844 of 1,001 times, and the checker folds µ/μ (NFKC). Deterministic; other fonts untouched. Bullets decoded silently. |
| 5 Wrapped digit run | Joined only when the characters are neighbours in the content stream (no space glyph written), left-aligned under the line they broke, that line is the full one, and the run is 10+ digits. Chrome also drops the space at ordinary word wraps, so a rule for letters or short runs would glue words. |
| 6 Character spacing | The space threshold is 0.18 em **plus** the glyph's `Tc` (read from the content stream), so letters of a spaced word are not split. |
| 8 (partly) | A space glyph that an OCR layer overlaps with the next letter (`1800m g/day`) is put back where the stream wrote it (OCR text only). |

## What is flagged, not decided (`check`, exit status 3)
Underlined `<`/`>` (rule exactly glyph-wide; kept as the author typed it — the document, not the converter, decides `≤`);
**clipped-out text** (dropped, with the text in the finding: it is not visible, and keeping it could publish masked text; this
changed Intended Use to end "in serum and" — `plasma.` is in the report); `(cid:N)` and map-less fonts; unmappable private-use/U+FFFD
(written `[U+XXXX]`, never blank); a shorter wrapped digit run; identifiers with a space in them (`K0013 10`, `04017.03 .01`), digits
mixed with O/l/I; any invisible-text layer — a scan is one **SCAN-OCR-LAYER** finding listing every number and identifier to check
against the page images; OCR picture tables; Docling-read PDFs. `info`: symbol-font exposure, even when decoding succeeded.

## Contract
Exit **0** nothing to decide (corrections may be listed) · **3** output written, `check` findings need a person (not a failure; `&&`
chains stop, on purpose) · **1** gate failed / error (`check_fidelity.py` 2: unreadable input). `check_fidelity.py` adds a zero-tolerance
comparison of quantities (number+unit), comparators, decimals/long numbers and identifiers between the PDF's characters (stream order,
clipped text excluded, symbols decoded; running headers and footers allowed, not required) and the AsciiDoc, plus the
private-use/U+FFFD/`(cid:N)` scan of the output (the old tokenizer ignored them: a lost µ passed at 100% recall). Open
`// DATA-CHECK [check]` comments keep the gate at 3 until a person deletes them.

## Results on the six real PDFs (no-OCR and default-OCR runs agree; output is deterministic)
- `K182063_decision_summary`: `6 µL`, `10 µL`, `α = 5%`, `3.0–20.0 (μg/mL)` (no interleaving); `plasma.` dropped + flagged. 1 check, 3 fixed, 1 info.
- `K182063_summary`: µ ×2 and α fixed, no private-use characters, Doc ID `04017.03.01`; 3 underlined `<` flagged (p15: `< 0.09`, `< 19%`, `< 30%`), `(cid:71)(cid:80)(cid:83)` flagged. 4 check, 3 fixed, 1 info.
- GUDID: Package DI `20758750002846`; 1 fixed, 0 check. `J27323` and `K063591_summary`: **output byte-identical to before, 0 findings** (no new false alarms).
- `K063591_decision_summary`: scan finding with 65 numbers/identifiers, `K0013 10` flagged, `1800 mg/day` repaired. 2 check.
- Rendered (Asciidoctor) HTML differs from the old output only where a fix is listed above; 168 tests pass (110 old, 58 new; mutation-checked).

## Remaining risks
Tuned on six documents: the checker's token rules (e.g. `O2`, TOC entries, titles built from footers) may need more exemptions elsewhere;
every false alarm is a stop for a human, which is the intended failure direction. Symbol-named fonts are assumed to hold Symbol codes (Latin
text in one would become Greek, but visibly: each use is listed). Text under a black redaction box is still in the text layer and not detected.
Not built (follow-up): render-and-OCR cross-check of each flagged number. `pdf_char_traits.py` patches pdfplumber internals (pinned 0.11.10 in
the lock; if they differ the converter reports `CLIP-ANALYSIS-UNAVAILABLE`). Docling output is flagged wholesale, not analysed.

## How to review
```bash
utilities/.venv/bin/python -m unittest discover -s utilities -p "test_*.py"          # 168 tests
utilities/.venv/bin/python utilities/document_to_asciidoc.py "<pdf>" -o work/raw/x.adoc --no-ocr; echo "exit $?"   # block, sidecar, exit 3
utilities/.venv/bin/python utilities/check_fidelity.py "<pdf>" work/raw/x.adoc ; echo "exit $?"
git diff utilities/pdf_to_asciidoc.py   # make_char/decode, line_units, join_units, mark_underlines, _audit_page, _finish_audit
```

## Proposed wording for `ike-dex-source` `.claude/skills/ingest-document` (a human applies it)
> **Data findings stop the ingest.** The converter and `check_fidelity.py` flag numbers, units, comparators, identifiers and symbols they cannot
> guarantee (`// DATA-CHECK` comments, `<output>.data-report.json`, a `DATA-INTEGRITY` console block, exit status 3). On exit status 3, or any
> `// DATA-CHECK [check]` comment, STOP before semantic-linebreak, decomposition or placing topics: list every `check` item (page, text) and the
> `fixed` ones to the user with AskUserQuestion; ask whether to leave each as converted, hand-correct it from the page image, or re-run with
> another engine or flags; apply the answers and delete resolved comments. A scan is always flagged: compare its numbers and identifiers with the
> page images. Never treat exit status 3 as a failure to bypass (`|| true`) or as noise.
