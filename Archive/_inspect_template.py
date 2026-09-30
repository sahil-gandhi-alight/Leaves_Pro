"""Inspect all yellow-highlighted runs in the Clarification Letter Template."""
import shutil, tempfile, os
from pathlib import Path
from docx import Document
from docx.enum.text import WD_COLOR_INDEX

src = Path(__file__).parent / "SME Docs" / "Clarification Letter Template.docx"
print(f"Source: {src}")
print(f"Exists: {src.exists()}, Size: {src.stat().st_size if src.exists() else 'N/A'}")

# Copy to temp to avoid OneDrive / lock issues
tmp = tempfile.mktemp(suffix=".docx")
shutil.copy2(str(src), tmp)
doc = Document(tmp)
os.unlink(tmp)

print("\n=== ALL YELLOW-HIGHLIGHTED RUNS (paragraphs) ===")
for pi, para in enumerate(doc.paragraphs):
    for ri, run in enumerate(para.runs):
        if run.font.highlight_color == WD_COLOR_INDEX.YELLOW:
            print(f"  P{pi} R{ri}: {run.text!r}  (para: {para.text[:100]!r})")

print("\n=== ALL YELLOW-HIGHLIGHTED RUNS (tables) ===")
for ti, table in enumerate(doc.tables):
    for row_i, row in enumerate(table.rows):
        for ci, cell in enumerate(row.cells):
            for pi, para in enumerate(cell.paragraphs):
                for ri, run in enumerate(para.runs):
                    if run.font.highlight_color == WD_COLOR_INDEX.YELLOW:
                        print(f"  T{ti}R{row_i}C{ci} P{pi} R{ri}: {run.text!r}")
