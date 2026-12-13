"""Read static HTML receipts without loading the page or its resources."""

from __future__ import annotations

import codecs
import re
from collections.abc import Iterable
from html import escape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path


HTML_RECEIPT_EXTENSIONS = frozenset({".html", ".htm"})
RECEIPT_DOCUMENT_EXTENSIONS = HTML_RECEIPT_EXTENSIONS | {".pdf"}
_MAX_HTML_BYTES = 8 * 1024 * 1024
_MAX_TEXT_LENGTH = 60_000
_MAX_PAGES = 12
_NON_CONTENT_TAGS = frozenset({
    "title", "script", "style", "template", "noscript", "iframe", "object", "svg", "canvas",
})
_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "br", "caption", "center", "dd", "div", "dl", "dt", "footer",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "p", "pre", "section", "table", "tr",
})
_CELL_TAGS = frozenset({"td", "th"})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all)\s*(?:!important\s*)?(?:;|$)",
    re.IGNORECASE,
)


class HtmlReceiptError(ValueError):
    """An HTML receipt cannot be read or converted."""


class _ReceiptTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._ignored_tag = ""
        self._ignored_depth = 0
        self._in_pre = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._ignored_depth:
            self._ignored_depth += tag == self._ignored_tag
            return
        if tag in _VOID_TAGS and tag not in _BLOCK_TAGS:
            return
        attributes = dict(attrs)
        if tag in _NON_CONTENT_TAGS or "hidden" in attributes or _HIDDEN_STYLE.search(attributes.get("style") or ""):
            if tag not in _VOID_TAGS:
                self._ignored_tag, self._ignored_depth = tag, 1
            return
        if tag == "pre":
            self._in_pre = True
        self._separate(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._ignored_depth:
            self._ignored_depth -= tag == self._ignored_tag
            return
        if tag == "pre":
            self._in_pre = False
        self._separate(tag)

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data if self._in_pre else re.sub(r"\s+", " ", data))

    def _separate(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in _CELL_TAGS:
            self.parts.append(" ")


def read_html_receipt_text(path: Path) -> str:
    with path.open("rb") as source:
        data = source.read(_MAX_HTML_BYTES + 1)
    if len(data) > _MAX_HTML_BYTES:
        raise HtmlReceiptError(f"{path.name} exceeds the 8 MiB HTML receipt limit. Save the receipt as a PDF or image.")
    parser = _ReceiptTextParser()
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            html = data.decode("utf-16")
        else:
            try:
                html = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                html = data.decode("windows-1252", errors="replace")
        parser.feed(html.replace("\0", "\ufffd"))
        parser.close()
    except (AssertionError, NotImplementedError, UnicodeError) as exc:
        raise HtmlReceiptError(f"Could not read {path.name} as HTML. Save the receipt as a PDF or image.") from exc
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    text = "\n".join(line for line in lines if line)
    if not text:
        raise HtmlReceiptError(f"No readable receipt text in {path.name}. Save the receipt as a PDF or image.")
    if len(text) > _MAX_TEXT_LENGTH:
        raise HtmlReceiptError(f"{path.name} has too much text. Save only the receipt pages as a PDF or image.")
    return text


def render_text_receipt_pdf(lines: Iterable[str]) -> bytes:
    """Typeset inert text on the shared PDF renderer thread."""
    import pymupdf

    story = pymupdf.Story(html="<br>".join(escape(line) for line in lines), em=12)
    with BytesIO() as output:
        writer = pymupdf.DocumentWriter(output)
        try:
            for _ in range(_MAX_PAGES):
                device = writer.begin_page(pymupdf.Rect(0, 0, 595, 842))
                more, _ = story.place(pymupdf.Rect(32, 32, 563, 810))
                story.draw(device)
                writer.end_page()
                if not more:
                    break
            else:
                raise ValueError(f"Receipt exceeds {_MAX_PAGES} PDF pages")
        finally:
            writer.close()
        return output.getvalue()


def render_html_receipt_pdf(path: Path) -> bytes:
    text = read_html_receipt_text(path)
    # Long unbroken identifiers can otherwise be clipped at the PDF page edge.
    wrapped = re.sub(r"\S{40}(?=\S)", r"\g<0>" + "\u200b", text)
    try:
        return render_text_receipt_pdf(wrapped.splitlines())
    except ValueError as exc:
        raise HtmlReceiptError(f"Could not convert {path.name}: {exc}. Save only the receipt pages.") from exc
