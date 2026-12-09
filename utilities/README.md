# utilities

Python helpers for the ingestion workflow. One shared virtual environment
(`utilities/.venv`, git-ignored) serves every script here.

## Setup

Install [Pandoc](https://pandoc.org/installing.html), a system dependency of
`document_to_asciidoc.py` that must be on your `PATH`, then create the environment:

```bash
./utilities/setup.sh            # creates .venv; installs requirements.txt and requirements-ocr.txt
./utilities/setup.sh --no-ocr   # skips the OCR packages (about 160 MB)
```

The environment was built with Python 3.14 (`PYTHON=python3.14 ./utilities/setup.sh`).
`docling` pulls in PyTorch and may lag the newest Python release; if installation fails,
choose an older interpreter and delete `utilities/.venv` first. Without bash (Windows), run
`python -m pip install -r utilities/requirements.txt` (and `-r utilities/requirements-ocr.txt`
for OCR) inside the environment.

`requirements.txt` holds the direct dependencies and `requirements-ocr.txt` the optional OCR
ones. `requirements.lock` is the `pip freeze` of the working environment; regenerate it after
changing dependencies: `utilities/.venv/bin/python -m pip freeze > utilities/requirements.lock`.

## Scripts

| Script | Purpose |
| --- | --- |
| `document_to_asciidoc.py` | Convert a `.pdf` or `.docx` to AsciiDoc. Tagged PDFs are read from their tags, untagged ones from their layout; scans and Word files go through Docling. |
| `pdf_to_asciidoc.py` | The tagged and layout engines: tables with spans and alignment, nested lists, heading levels, inline styles, pictures at stored resolution. |
| `picture_tables.py` | OCR for tables a PDF stores as pictures (RapidOCR, Tesseract and EasyOCR vote). Used by both engines unless `--no-ocr`. |
| `check_fidelity.py` | Compare a converted `.adoc` with its source PDF. Exits 1 when a gate fails, 3 when data findings need a decision. |
| `data_integrity.py` | The data-integrity report shared by the converter and the checker: symbol-font decoding, findings, `// DATA-CHECK` comments, the number/unit/identifier comparison. |
| `pdf_char_traits.py` | Teaches pdfplumber to report what it leaves out (clip rectangle, text render mode, glyph code, character spacing, font text map). Imported by the other scripts. |

```bash
utilities/.venv/bin/python utilities/document_to_asciidoc.py input.pdf -o work/raw/input.adoc
utilities/.venv/bin/python utilities/check_fidelity.py input.pdf work/raw/input.adoc
utilities/.venv/bin/python utilities/check_fidelity.py input.pdf work/raw/input.adoc \
    --rendered rendered.pdf --diff-dir work/diff     # also compare appearance
```

`work/` is git-ignored scratch space; pictures go to `work/raw/images/`. The output is raw
conversion only: continue with `semantic-linebreak` and decomposition as described in the
repository README.

## Engines

`--engine auto` (the default) picks a reader for each PDF:

| Engine | Used when | Reads |
| --- | --- | --- |
| `tagged` | the PDF has a structure tree (Word and Acrobat exports do) | paragraphs, lists, tables and headings from the tags |
| `layout` | it has a text layer but no tags (FOP, print-to-PDF) | the same, guessed from the page layout |
| `docling` | it is a scan, a `.docx`, or you ask for it | Docling, Markdown, Pandoc: slow, flatter output |

Force one with `--engine tagged|layout|docling`; a forced engine that cannot read the file stops
with an error. The summary line names the engine used. Tagged and layout take seconds.

Both engines take bold, italic, superscript and subscript from fonts and baselines, and recover
table spans, column widths and alignment from the drawn cell borders (tags carry no spans).
Running headers, footers and page numbers are dropped (`--ignore REGEX` adds more).

**Tables over a page break** are one AsciiDoc table: a part with the same columns that repeats the
header (or starts at the top of the page where the last ended) joins the one above, and a header row
repeated inside a table is written once, as the first row with `options=header`. The rendered PDF
repeats that header on every page again. A header with a cell spanning down (a two-row header) cannot be
the AsciiDoc header row, so its cells become row headers (`h`). Where the tags state spans (a Chrome
export does) they are used when the page borders do not explain the cells.

**A cell a page break cuts** goes on over the break: the first row of the next page has nothing of its own in the
cell's columns (no box, or an empty box at the top of the page under a cell that ended at the foot of the one
before), so the cell above spans that row too and the empty cells are dropped (`.3+|Human Cells`, not a row that
opens with blank cells). A word of a repeated header that the tags filed with a cell of the page before ("Res" in
a data cell, "ult" in the header) goes back to the header, so the repeat matches and is written once.

**A table of two sections** under one caption (a 2021-2022 section, then a 2016-2017 section, each with its own
header band) stays one table and is written with no header group (`options=noheader`, the header rows kept as
bold row headers): a header group can only be the first rows, and a PDF would repeat it over the other section's
rows on a page break. A banner row of one cell ("Fungi", "Gender") is not a header band.

**Cell alignment** is measured per cell from the text against its drawn box (left, centred, right; text that fills
the box says nothing). Each column takes the alignment most of its cells have, and a cell is marked only where it
differs. Two points keep this right across page breaks: a cell on a continuation page is judged against the box
as drawn on its own page (the table is drawn at a different x on each page, and the boxes are moved to line the
columns up, not the characters), and the mark is written against the column Asciidoctor will apply, which is the
cell's place among the cells written in its row, so a cell after one that spans down gets its own mark. A left
cell in a centred column is written `<`, not left blank.

**Lists set in aligned columns** (an item and its quantity in "Materials Provided", with nothing drawn between the
columns, on a layout-engine page) become a borderless table (`frame=none,grid=none`): the right-hand text starts
at one x on three or more lines and is short, the left lines below the last quantity stay in the list, and a
wrapped line stays with its item.

**Footnotes and marks**: a character raised against the one before it by a third of the type size is a
superscript even where the line's median baseline sits between the two (a cell holding only "2d"), and a line
that opens with a raised mark starts the next footnote. A paragraph that opens with `[` and ends with `]` is
guarded with `{empty}`: Asciidoctor reads it as a block attribute list and prints nothing of it.

**Tables the tags get wrong** (tagged engine): each marked-content id's page is read from the structure tree
(`structure_pages.py`), not guessed from where the ids restart. A row repeated at the top of the next page is the
header whatever its style. Text the tags leave out of a table (a page of it tagged as one run, or all of it in one
"cell") is filed by the page's borders; a ruled grid left in the text is a table. A row tagged apart whose box is a
cell's box joins that cell, and the rest of a row a page break cut joins the cell it continues. Text on its side
is read along its own direction. When borders cannot explain the spans, cells go in the column they start in.
A producer can also tag one drawn cell as two (a range "0.47 – 35.7" as two cells under a header spanning both); when
the columns the tags state differ from the columns the page draws, the tags' grid is dropped and the drawn borders
decide the spans. The `cols` of a table with no known widths carries the measured alignment of each column.
Text tagged into a cell above, on a later page and outside that cell's column (a header cell the producer tags
as part of the previous row), is released and filed by the borders into the row it sits in. A table of figures
whose top rows have none (and no tag or bold marks them) gets those rows as its header; a table of names and
values does not.

**Furniture and titles**: a picture is page furniture only when the same picture sits in the same place on at
least half the pages (never fewer than two): a letterhead on page 1 alone is kept as a picture. When the PDF
names no title (its own is empty, an editor default, or the file's name), the title is the centred heading
that opens page 1.

**Callouts** (both engines) become admonitions. A bold "Note", "Important", "Warning", "Caution" or "Tip"
set in the margin beside a box (taken out before lines are grouped, since it would join the lines above and
below it) marks the paragraphs between the rules above and below it, or else the paragraph beside it;
a paragraph that opens with "Note:" does too. One paragraph is written `NOTE: text`; several, or a
list, a `[NOTE]` block between `====` lines.

**Captions** ("Table 6. ...", "Figure 2: ...", in bold, italic or a `Caption` tag, within a few
points of a table or picture) become the block title (`.Table 6. Title`) with an anchor
(`[[table-6]]`). A table looks for its caption above first, a picture below. The label stays in the title
text, so the header gets `:table-caption!:` / `:figure-caption!:` and Asciidoctor does not number again.

**Links**: a link annotation to a web or mail address is written as a link macro, with the annotation's own
text as its `title` (a PDF viewer's tooltip) when it has one. Links to a file path or a bookmark of the
author's machine (a Word document's internal references) are left as text. **Underlines**: a thin line right
under a run of words that starts and ends with them (a rule or cell border runs beyond its text) is
`[.underline]##text##`, whole words only; linked text is left to its link. Hover text is only carried where the
PDF has it: a Chrome or Word export drops HTML `title` attributes, so GUDID's underlined labels have none.
Asciidoctor shows a link `title` in HTML and Prince writes it into the PDF link annotation.

**Title and notice** on one line: a gap is judged in ems of the smaller type where the size changes by half
or more, so a large title and a small notice beside it are two lines, and "Notice:" is a callout.
**Lists of tables and figures**: the entries are rebuilt from the captions as cross references
(`xref:table-1[...]`) under the original title, with no page numbers; with no caption of that kind to list
they are dropped with the contents.

**Text on pictures**: labels wholly inside a picture leave the text flow and go into the picture's
description (`Text in the picture: ...`), so they neither run into the body text nor sit between a picture
and its caption. Text level with a tall picture and just beside it is told apart by its layout: words in two
or more columns and three or more rows, with a gutter no row crosses and most rows reaching into two columns
(running text never does), are a table, written after the picture; a few loose labels go into the description.
The text layer is what separates this from a picture of a table: its characters are real text, which a scan's
are not (those go to OCR). Areas drawn with curves (logos, symbols, icons) are written as pictures too; one inside a table
cell goes in the cell as an inline image. A drawing in the same place on three pages is furniture.

**Reading order** (tagged): paragraphs set in columns that position order would read row by row (the two
columns of a record) follow the tags instead.

**Tagged** engine: the tag tree says what is a paragraph, list item, table cell, heading (`H1`-`H6`)
or contents entry (dropped, `:toc:` added).

**Layout** engine: with no tags, it decides from the page.

- **Paragraphs** break when the line distance exceeds the page's measured line pitch by a third, or
  at a change of type size or boldness, a dedent, or a short last line after a full stop. A paragraph
  over a page break is joined when it stops near the foot of the page without one.
- **Tables** are those drawn with ruling lines. A wholly bold cell is a header; a lone box is text.
- **Headings** come from numbering and, if unnumbered, from bold text larger than the body. Large
  text ahead of the first numbered heading (a cover) stays text, except the one largest line on
  page 1, which becomes the document title.
- **Running furniture** is a line that repeats at the same height on half the pages (at least two),
  so a one-page document keeps its header.

**Lists and headings** (both engines): labels `1.`, `1)`, `(1)`, `a.`, `a)`, `(a)`, `A.`, `i.`, `II)`,
`(iv)`, bullet glyphs and dashes. A lone `i`, `v`, `x` is a letter when it continues the alphabet,
else a roman numeral. Lists nest by indentation, and a different label type at the same indent
opens a sub-list. Heading schemes nest in the order they open and return to their own level when
they recur; levels never skip. AsciiDoc writes its own markers, so `a)` comes out as `a.` and all
bullet glyphs become plain bullets.

**Pictures** are written to `images/` as stored in the PDF (JPEG bytes unchanged, other formats as
lossless PNG, soft masks kept as alpha), with a `// REVIEW` comment. A picture the page rotates, mirrors
or stencils is saved as a render of its page area (at least 200 dpi). Logos in the page margin or
repeated on several pages are dropped.

## Data integrity: numbers, units, comparators, symbols

A PDF's text layer can be wrong about the data of a document without any text going missing, and a check that reads
the same layer cannot see it. Found in real documents: a Symbol-font `µ` whose text map says `m` ("6 mL" for "6 µL"),
private-use codes that render as nothing, a `<` with a rule drawn under it (an author's `≤`), a table cell's last line
clipped out of view that interleaves letter by letter with the cell below, a 14-digit identifier broken in two by a wrap,
character spacing that splits "04017.03.01", a font with no text map (`(cid:71)`), and a scan whose hidden OCR layer
misreads stamps and rare characters. The converter therefore **corrects what it can deterministically and flags the
rest**. It never fails on these; it never stays silent either.

| Problem | Treatment |
| --- | --- |
| Symbol-font letter (`m`, `a`, ...) or Word private-use code (`U+F06D`) | **Fixed**: decoded through the Symbol encoding by font name (`m`→`µ` U+00B5, `a`→`α`, `£`/`U+F0A3`→`≤`, ...). Each use is recorded (`fixed`, with page and context); the font is listed as an exposure (`info`). Bullets are decoded silently. |
| Private-use, U+FFFD, or a glyph nothing can decode | Written as a visible `[U+XXXX]` (never blank or invisible) and **flagged** (`check`). |
| `(cid:N)` (font with no text map) | Kept as written and **flagged** where it stands, plus the font. |
| `<`/`>` with a rule exactly its own width under it | Kept as the text layer has it (the author typed `<`) and **flagged**; decide from the page image. |
| Text clipped out of view (a cell cut short, or text deliberately masked) | **Dropped and flagged** with the dropped text: it is not on the page, and keeping it could publish redacted text. |
| Digit run broken by a line wrap with no space glyph (a DI in a narrow cell) | **Fixed** (joined) when it is a stream-adjacent, aligned run of 10+ digits; a shorter one is kept apart and **flagged**. |
| Character spacing (`Tc`) | The space threshold now includes it, so spaced letters are not split. |
| Identifier with a space in it (`K0013 10`, `2075875000284 6`, `04017.03 .01`), digits mixed with `O`/`l`/`I` | **Flagged** (text scan of the output). |
| Scan (invisible OCR layer) | **Flagged** once: every number and identifier is unverified; the numbers are listed in the report. |
| Table read by OCR from a picture | **Flagged** (the cells needing a look were already in `// Check` comments). |

**Where it is reported.** For every conversion: `// DATA-CHECK [check|fixed] CODE pN ...` comments next to each item (above
the table for an item inside one, since a comment inside would become cell text) and a summary block under the title;
`<output>.data-report.json` (removed when there are no findings); and a `DATA-INTEGRITY` block on the console that ends,
when something needs review, with an instruction to an AI assistant to **stop, list the items, and ask the user**
(AskUserQuestion) whether to leave each as converted, correct it by hand, or re-run with another engine, before
anything is placed. `check_fidelity.py` repeats the findings in its report.

**Exit status** (`document_to_asciidoc.py` and `check_fidelity.py`): `0` nothing needs a decision (automatic corrections
may still be listed); `3` the output was written but one or more `check` findings need a human decision (not a failure:
a `&&` chain still stops there, on purpose); `1` a gate failed or the conversion errored (`check_fidelity.py` uses `2`
for unreadable input). `info` and `fixed` findings never change the status.

**What the checker adds** (`check_fidelity.py`, "Data integrity"): numbers, units (µL, mg/dL, %, °C ...), comparators
(`< > ≤ ≥ ±`) and identifiers (K-numbers, DIs, dates, phone numbers) are read from the PDF's characters (in content-stream
order, clipped text excluded, symbol fonts decoded) and compared with the AsciiDoc as multisets with **no tolerance**
(running headers and footers are allowed in the AsciiDoc but not required of it; a title may repeat them). Private-use
characters, U+FFFD, `(cid:N)` and broken identifiers in the AsciiDoc are findings (the word tokenizer ignores them, which
is how the gate once passed at 100% recall with a missing µ). Fonts that are symbol-named or have no text map, signs the
author underlined, clipped text and invisible OCR text are listed. Open `// DATA-CHECK [check]` comments in the file keep the
report open until a person has decided and deleted them.

Not covered: an OCR cross-check of each number against a render of the page (a human compares the page images
for items flagged `check`); redaction by a black box over live text (the text layer still holds it); `≤`/`≥` typed as `<`/`>`
with no rule; Wingdings glyphs other than bullets (flagged as unreadable); numbers inside pictures.

## OCR for picture tables

A PDF may hold a table as a picture, with no text underneath. With OCR on (the default; `--no-ocr`
turns it off), the tagged and layout engines rebuild it as AsciiDoc:

1. **Structure**: OpenCV finds the ruling lines, and a cell merges with its neighbour where the line
   between them is missing (spans). A picture without a clear grid stays a picture.
2. **Text**: each cell is cut into lines, and RapidOCR, Tesseract and EasyOCR read the same line images.
3. **Vote**: the most common reading wins once implausible ones are set aside (`97.7% (173/177)` must
   match its fraction; words must occur in the document's own text). Cells with no majority, or with
   ink nothing read, are listed in `// Check ...` comments above the table; the picture stays in a
   commented-out `image::` line.

Header cells come from gray shading, and text outside the grid becomes a paragraph. Two engines
suffice; with fewer, OCR is skipped with a note.

- **Downloads**: nothing is fetched at install time or with `--no-ocr` (which never imports the OCR
  code). The first OCR run downloads about 110 MB: Tesseract English data (~15 MB, in
  `~/.cache/ike-dex-docs/tessdata`) and EasyOCR (~93 MB, in `~/.EasyOCR`). RapidOCR's models ship in
  its wheel, which Docling installs anyway.
- **Pros**: real, searchable tables with spans and headers; three engines cross-check each other; local.
- **Cons**: needs `easyocr` and `tesserocr` (`requirements-ocr.txt`, ~160 MB; `setup.sh --no-ocr` skips
  them); adds seconds per table; ruled tables and English only; bold and italic are lost; flagged cells
  need checking against the picture, and `check_fidelity.py` cannot verify OCR text.

On K230440's five picture tables (475 cells) the vote matched a reference read from arithmetic and
vocabulary on every cell. That is one document: compare any table that matters with its picture.

## Known limitations

Always review output against the source (`check_fidelity.py`, then the page images).

- **Pictures with text** that are not ruled tables (scans, charts), or any picture under `--no-ocr`,
  stay pictures, flagged for transcription.
- **Side-by-side columns** split at gaps over three ems; a tagged PDF reads them in tag order, an
  untagged one in visual row order.
- **Contents**: the entries and the title over them are dropped (`:toc:` is added).
- **Borderless tables** are found from their text only beside a picture, or as a list of two aligned
  columns (item and quantity); any other table the layout engine needs ruling lines for.
- **A numbered list with nested bullets** converts correctly from a clean PDF (tested), but the Rev. C insert
  (17.1) lost its numbers: that PDF is needed to find why.
- **A page break inside a table** repeats only the header the AsciiDoc has, so the header of a two-section table is
  not repeated at all; a header orphaned at the foot of a page (K231481 Table 6) is a rendering matter for the theme.
- **Pictures of charts and diagrams** stay pictures with the text on them in the description.
- **Layout guesses** fail on tables without ruling lines, unlabelled lists and headings in body type.
- **Unsupported**: cell shading, borders and fonts; a block that follows a nested list attaches to its
  last bullet.
- **Tables without drawn borders** fall back to the tag rows, padded to the widest, with a
  `// Cell spans could not be recovered` comment.
- **Docling** flattens heading levels, drops inline formatting, splits tables across pages and handles
  vector shapes poorly. Pictures Pillow cannot read (`.emf`, `.wmf`) are skipped with a warning.

## Checking a conversion

`check_fidelity.py` parses the AsciiDoc with Pandoc and compares it with the PDF:

- **Text**: content and order of the PDF's words, with the weakest pages listed. A tagged PDF supplies
  words in tag order, without untagged text or contents entries. An untagged one uses the text layer
  minus repeating headers and footers; with ruled tables, order is judged on the text between them,
  since drawing order inside a table need not run row by row.
- **Tables**: from the tags (a header repeated on each page counts once), or for an untagged PDF from its
  ruling lines (the same kind of guess the layout engine makes, so look at the page too). Each table must be matched by AsciiDoc table(s) with
  its text and every row of two or more filled cells in order. Extra rows are reported, not failed.
  Spans are checked only through cells per row.
- **Columns**: independent of the tags, the columns the page draws (ruling-line edges within 7 pt count as one,
  an edge must run along at least half the table's height, a strip with no text is not a column) must equal the
  AsciiDoc table's column count, either as drawn or counting only strips with text. A table whose tags split its cells
  is then exempt from the Tables check, which trusts those tags. Ruled tables the text does not match are counted,
  not failed; borderless tables are not covered.
- **Pictures**: pages with a picture are flagged; its text is not in the text layer. OCR tables show
  as AsciiDoc tables with no tagged match.
- **Reading order of a tagged PDF** is judged on the tag order, with a run that holds several columns put column by
  column. A cell the tags split over a page break reads page by page there and whole in the AsciiDoc, so the rest of
  such a cell (a table run on the next page outside the cells that began on the previous one, or the later-page
  marks of a cell spanning pages) is judged on its own: cut into the cells it holds where the reading position jumps
  back up the page, each checked in order against the AsciiDoc cell sharing most of its words. A run that does not cut
  into cells reading in order stays in the main check, and the words of every run still count for content recall.
  The report names how many words were judged this way.
- **Table cells** the tags split in two that the page draws as one (a label spanning two columns) count as one when
  the two read together exactly as one AsciiDoc cell and neither part is a cell of the AsciiDoc itself.
- **Rendering**: the AsciiDoc is also rendered by Asciidoctor, and each word Pandoc read is looked for in the page. A run
  of three or more words (with letters in them) that Pandoc reads and the page lacks is a paragraph that did not render
  (a line Asciidoctor takes for a block attribute list); this fails. Skipped when `asciidoctor` is not installed.
- **Banner rows**: a table row of one filled cell ("Fungi" over the rows below) adds too few letters to move a table's
  cell recall, so each is looked for by itself, as a cell of its table or anywhere in the text; one found nowhere fails.
- **Unruled tables**: a table written with `frame=none,grid=none` is a list the PDF sets in columns, not a ruled table,
  so its words are judged in the text order.
- **Links, pictures, captions, callouts**: each is counted in the PDF with code of the checker's own, not the
  converter's, so a shared mistake cannot hide. Link annotations to web or mail addresses against the
  AsciiDoc's links (distinct targets; a missing one fails); pictures and curve drawings against image
  macros plus OCR tables, with a blank picture file (wholly transparent or one flat colour) failing and a
  shortfall a warning; "Table 6." lines against block titles; bold Note/Important labels against
  admonitions. They were added after the checker passed a converter that dropped links, left a diagram
  invisible, and lost two callouts.
- **Structure**: flat heading levels, list item counts, and italic or bold words against the fonts
  (table headers count as bold by style).
- **Appearance** (`--rendered`): per-page similarity of a PDF rendered from the AsciiDoc. It means
  something only with the source's page size and fonts, so read it as a guide; `--diff-dir` writes
  side-by-side images.

- **Data integrity**: see the section above; findings are not gates, and give exit status 3.

Gates are adjustable (`--min-content`, `--min-order`, `--min-cells`, `--min-shape`, `--min-appearance`).

## Tests

```bash
utilities/.venv/bin/python -m unittest discover -s utilities -p "test_*.py"
```

`test_utilities.py` builds pages, lines and cells in memory, so it needs no sample documents
(escaping tests use Asciidoctor and skip without it). `test_data_integrity.py` writes small PDFs by hand (a Symbol font
whose text map says `m`, private-use codes, an underlined `<`, text clipped under a table cell, a wrapped identifier,
character-spaced text, a font with no text map, a scan) and checks them through the converter, the command line and the
gate; the gate tests need Pandoc. Add a case for every defect you fix.

## Adding a utility

1. Put the script in this directory.
2. Add its dependencies to `requirements.txt`.
3. Re-run `./utilities/setup.sh` and add a row to the table above.
