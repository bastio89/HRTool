from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter

from fast_cvjob_parsing.app.errors import InvalidPDFError
from fast_cvjob_parsing.app.parser import extract_text_blocks


FIXTURE = Path(__file__).parents[1] / "testdaten" / "Java Developer Sopra Steria.pdf"


def test_extract_text_blocks_preserves_text_position_and_font_size():
    blocks = extract_text_blocks(FIXTURE.read_bytes())

    assert blocks[0].text == "Java Developer"
    assert blocks[0].page == 0
    assert blocks[0].bbox[0] > 0
    assert blocks[0].bbox[1] < blocks[1].bbox[1]
    assert blocks[0].font_size > blocks[1].font_size
    assert any("Product Ownern" in block.text for block in blocks)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "The uploaded file is empty."),
        (b"not a PDF", "The uploaded file is not a valid PDF."),
    ],
)
def test_extract_text_blocks_rejects_invalid_input(data, message):
    with pytest.raises(InvalidPDFError, match=message):
        extract_text_blocks(data)


def test_extract_text_blocks_rejects_pdf_without_text():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = BytesIO()
    writer.write(output)

    with pytest.raises(InvalidPDFError, match="The PDF contains no extractable text."):
        extract_text_blocks(output.getvalue())


@pytest.mark.parametrize("password", ["secret", ""])
def test_extract_text_blocks_rejects_encrypted_pdf(password):
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(password)
    output = BytesIO()
    writer.write(output)

    with pytest.raises(InvalidPDFError, match="Password-protected PDFs are not supported."):
        extract_text_blocks(output.getvalue())
