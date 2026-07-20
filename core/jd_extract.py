"""
jd_extract.py — pull plain text out of an uploaded JD file.

Supports PDF, DOCX, TXT/MD. Returns clean text ready for Agent 1.

Deliberately dependency-light and defensive: a JD can arrive as a scanned PDF
(no text layer), a weird DOCX, or mojibake. We extract what we can and tell the
user honestly when there's nothing to extract, rather than silently feeding
empty text to the analyzer.
"""
from __future__ import annotations
import io


def _clean(text: str) -> str:
    # collapse the runaway whitespace PDF/DOCX extraction usually produces
    lines = [ln.rstrip() for ln in text.splitlines()]
    out, blanks = [], 0
    for ln in lines:
        if ln.strip():
            out.append(ln)
            blanks = 0
        else:
            blanks += 1
            if blanks <= 1:          # keep single blank lines, drop runs
                out.append("")
    return "\n".join(out).strip()


def from_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return _clean("\n".join(parts))


def from_docx(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    # tables often hold requirement grids in JD templates
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return _clean("\n".join(parts))


def from_txt(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return _clean(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return _clean(data.decode("utf-8", errors="replace"))


def extract(filename: str, data: bytes) -> tuple[str, str | None]:
    """
    Returns (text, warning). warning is None on clean extraction.

    Never raises on a bad file — a recruiter uploading a scanned PDF should get
    a helpful message, not a stack trace.
    """
    # 10MB limit check
    if data and len(data) > 10 * 1024 * 1024:
        return "", "File is too large (maximum 10MB). Upload a smaller file or paste the text directly."

    name = filename.lower()
    try:
        if name.endswith(".pdf"):
            text = from_pdf(data)
            if len(text) < 40:
                return text, ("This PDF has almost no extractable text — it may be "
                              "scanned/image-only. Paste the JD text directly instead.")
            return text, None
        if name.endswith((".docx",)):
            return from_docx(data), None
        if name.endswith((".txt", ".md")):
            return from_txt(data), None
        if name.endswith(".doc"):
            return "", ("Old .doc format isn't supported. Save as .docx or paste the text.")
        # unknown extension — try text
        return from_txt(data), f"Unknown type '{name}' — read as plain text."
    except Exception as e:
        return "", f"Could not read {filename}: {e}. Try pasting the text directly."
