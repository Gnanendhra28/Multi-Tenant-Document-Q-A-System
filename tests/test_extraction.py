from uuid import uuid4

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from io import BytesIO

from app.extraction import Loader, Normalizer, PipelineError, RecursiveChunker
from app.settings import Settings


def sample_pdf():
    writer = PdfWriter()
    writer.add_metadata({"/Title": "Handbook"})
    for word in ("First", "Second"):
        page = writer.add_blank_page(200, 200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F 12 Tf 20 50 Td ({word}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_extraction_and_offsets():
    settings = Settings(chunk_size=64, overlap=10)
    loader = Loader(settings)
    pdf = loader.load("policy.pdf", "application/pdf", sample_pdf())
    assert pdf.pages == ["First", "Second"] and pdf.metadata["title"] == "Handbook"
    text = Normalizer().normalize(("été\r\n\r\n" + "食事 policy. " * 20))
    assert loader.load("p.txt", "text/plain", text.encode()).pages == [text]
    pages = [text, "", "last"]
    splitter = RecursiveChunker(settings)
    doc = str(uuid4())
    chunks = splitter.split(doc, pages)
    assert chunks == splitter.split(doc, pages)
    assert chunks[-1].page == 3
    for chunk in chunks:
        assert chunk.content == pages[chunk.page-1][chunk.start:chunk.end]
    first = [c for c in chunks if c.page == 1]
    assert first[0].start == 0 and first[-1].end == len(text)
    assert all(b.start == a.end - 10 for a, b in zip(first, first[1:]))


@pytest.mark.parametrize("name,mime,data,status", [
    ("a.txt", "text/plain", b"", 422), ("a.txt", "text/plain", b"\xff", 422),
    ("a.txt", "application/pdf", b"x", 415), ("a.pdf", "application/pdf", b"%PDF-bad", 422),
    ("a.txt", "text/plain", b"xx", 413)])
def test_invalid(name, mime, data, status):
    with pytest.raises(PipelineError) as err:
        Loader(Settings(max_bytes=1 if status == 413 else 100)).load(name, mime, data)
    assert err.value.status == status
