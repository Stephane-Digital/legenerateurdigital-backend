"""Bounded local extraction. No AI, network, or persistent extracted text."""
import os
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

MAX_INPUT = 10 * 1024 * 1024
MAX_TEXT = 100_000
MAX_PAGES = 100

class ExtractionError(ValueError):
    pass

def extract_document(filename, payload):
    if not payload or len(payload) > MAX_INPUT:
        raise ExtractionError("invalid_size")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".pdf", ".docx", ".txt", ".csv", ".md"}:
        raise ExtractionError("unsupported_format")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "services.business_document_extraction", suffix],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=20, check=False, close_fds=True,
            env={"PATH":os.defpath,"LANG":"C.UTF-8","LC_ALL":"C.UTF-8","PYTHONNOUSERSITE":"1"},
        )
        if proc.returncode or len(proc.stdout) > 700_000:
            raise ExtractionError("extraction_failed")
        result = json.loads(proc.stdout)
        if "error" in result:
            raise ExtractionError(result["error"])
        return result
    except subprocess.TimeoutExpired:
        raise ExtractionError("extraction_timeout") from None

def _extract(suffix, payload):
    parts = []
    size = 0
    truncated = False
    def add(value):
        nonlocal size, truncated
        value = value.replace("\x00", "")
        remaining = MAX_TEXT - size
        if len(value) > remaining:
            truncated = True
        parts.append(value[:remaining])
        size += min(len(value), remaining)
    if suffix == ".pdf":
        if not payload.startswith(b"%PDF-"):
            raise ExtractionError("invalid_format")
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(payload))
        if reader.is_encrypted:
            raise ExtractionError("encrypted_document")
        if len(reader.pages) > MAX_PAGES:
            raise ExtractionError("page_limit")
        for page in reader.pages:
            add((page.extract_text() or "") + "\n")
            if size >= MAX_TEXT:
                truncated = True
                break
    elif suffix == ".docx":
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > 1000 or sum(e.file_size for e in entries) > 40 * 1024 * 1024:
                raise ExtractionError("archive_limit")
            if any(e.flag_bits & 1 for e in entries):
                raise ExtractionError("encrypted_document")
            if "word/document.xml" not in archive.namelist():
                raise ExtractionError("invalid_format")
        from docx import Document
        doc = Document(io.BytesIO(payload))
        for paragraph in doc.paragraphs:
            add(paragraph.text + "\n")
            if size >= MAX_TEXT:
                truncated = True
                break
        if not truncated:
            for table in doc.tables:
                for row in table.rows:
                    add(" | ".join(cell.text for cell in row.cells) + "\n")
                    if size >= MAX_TEXT:
                        truncated = True
                        break
                if truncated:
                    break
    else:
        try:
            value = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ExtractionError("invalid_encoding") from None
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ExtractionError("invalid_format")
        add(value)
    value = "".join(parts).strip()
    return {"text": value, "format": suffix[1:], "truncated": truncated,
            "status": "ready" if value else "no_text", "trust": "untrusted_document"}

if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    try:
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        if not data or len(data) > MAX_INPUT:
            raise ExtractionError("invalid_size")
        result = _extract(sys.argv[1], data)
    except ExtractionError as exc:
        result = {"error": str(exc)}
    except Exception:
        result = {"error": "invalid_document"}
    print(json.dumps(result, ensure_ascii=True))
