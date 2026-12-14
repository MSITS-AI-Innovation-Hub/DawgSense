"""Build synthetic PDF and DOCX from eval-01 E01-S3 text (no real DPS data)."""
from __future__ import annotations

import io
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GOLD = REPO / "eval" / "dataset" / "eval-01.json"


def e01_s3_passages():
    data = json.loads(GOLD.read_text(encoding="utf-8"))
    stmt = next(s for s in data["statements"] if s["statementId"] == "E01-S3")
    return [sg["text"] for sg in stmt["segments"]]


def make_minimal_pdf(pages: list[str]) -> bytes:
    """Very small multi page PDF with one text line per page (synthetic)."""
    out = io.BytesIO()
    objects = []
    # Catalog / pages built after content objects.
    content_ids = []
    for i, text in enumerate(pages):
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")[:200]
        stream = f"BT /F1 12 Tf 50 700 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
        content_ids.append(None)  # filled later
        objects.append(("stream", stream))

    # We build object numbers: 1=Catalog 2=Pages 3=Font then pairs of Page+Content
    # Simpler: write with known offsets using a second pass.
    parts: list[bytes] = [b"%PDF-1.4\n"]
    offsets = [0]

    def add_obj(body: bytes):
        offsets.append(sum(len(p) for p in parts))
        parts.append(f"{len(offsets) - 1} 0 obj\n".encode() + body + b"\nendobj\n")
        return len(offsets) - 1

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    for text in pages:
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")[:180]
        stream = f"BT /F1 12 Tf 50 700 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
        content_id = add_obj(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_id = add_obj(
            f"<< /Type /Page /Parent 0 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    pages_id = add_obj(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode())
    # Patch Parent references: rewrite is awkward; emit Pages first next time.
    # Fix Parents by regenerating page objects is heavy; use a single rebuild:
    parts = [b"%PDF-1.4\n"]
    offsets = [0]

    def add(body: bytes):
        offsets.append(sum(len(p) for p in parts))
        parts.append(f"{len(offsets) - 1} 0 obj\n".encode() + body + b"\nendobj\n")
        return len(offsets) - 1

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    content_ids = []
    for text in pages:
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")[:180]
        stream = f"BT /F1 12 Tf 50 700 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
    # Placeholder pages id = will be after pages
    pages_obj_num = len(offsets) + len(pages)  # after we add page objs, then pages
    page_ids = []
    for cid in content_ids:
        page_ids.append(
            add(
                f"<< /Type /Page /Parent {pages_obj_num} 0 R /MediaBox [0 0 612 792] "
                f"/Contents {cid} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
            )
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    actual_pages_id = add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode())
    assert actual_pages_id == pages_obj_num, (actual_pages_id, pages_obj_num)
    catalog_id = add(f"<< /Type /Catalog /Pages {actual_pages_id} 0 R >>".encode())
    xref_pos = sum(len(p) for p in parts)
    xref = [b"xref\n", f"0 {len(offsets)}\n".encode(), b"0000000000 65535 f \n"]
    for off in offsets[1:]:
        xref.append(f"{off:010d} 00000 n \n".encode())
    parts.extend(xref)
    parts.append(f"trailer\n<< /Size {len(offsets)} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return b"".join(parts)


def make_docx(passages: list[str]) -> bytes:
    """DOCX with one paragraph per passage via python-docx."""
    from docx import Document

    doc = Document()
    for p in passages:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def write_fixtures(out_dir: Path | None = None):
    out_dir = out_dir or (REPO / "infra" / "tests" / "fixtures")
    out_dir.mkdir(parents=True, exist_ok=True)
    passages = e01_s3_passages()
    # 3 page PDF: one gold sentence per page (synthetic).
    pdf = make_minimal_pdf(passages)
    docx = make_docx(passages)
    (out_dir / "E01-S3.3page.pdf").write_bytes(pdf)
    (out_dir / "E01-S3.docx").write_bytes(docx)
    (out_dir / "E01-S3.txt").write_text("\n\n".join(passages) + "\n", encoding="utf-8")
    return {"pdf": out_dir / "E01-S3.3page.pdf", "docx": out_dir / "E01-S3.docx", "passages": passages}


if __name__ == "__main__":
    paths = write_fixtures()
    print({k: str(v) if hasattr(v, "name") else v for k, v in paths.items()})
