"""Extract documents locally from an exported RFC 822 email without loading external resources."""
from __future__ import annotations

import io
import re
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from hashlib import sha256
from html import escape
from html.parser import HTMLParser

from receipt_previews import PDF_RENDERER

_MAX_BYTES = 32 * 1024 * 1024
_EXTENSIONS = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "template", "blockquote", "noscript", "svg"}:
            self.hidden.append(tag)
        elif tag in {"div", "br", "p", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        if tag in {"td", "th"}:
            self.parts.append(" ")
        elif tag in {"div", "tr", "p", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def _body_pdf(lines: list[str]) -> bytes:
    import pymupdf

    # Never pass untrusted HTML, URLs, attachments or headers to an HTML renderer.
    story = pymupdf.Story(html="<br>".join(escape(line) for line in lines), em=12)
    output = io.BytesIO()
    writer = pymupdf.DocumentWriter(output)
    try:
        for _ in range(12):
            device = writer.begin_page(pymupdf.Rect(0, 0, 595, 842))
            more, _ = story.place(pymupdf.Rect(32, 32, 563, 810))
            story.draw(device)
            writer.end_page()
            if not more:
                break
        else:
            raise ValueError("Email receipt exceeds 12 pages")
    finally:
        writer.close()
    return output.getvalue()


def email_documents(content: bytes) -> list[tuple[str, bytes]]:
    """Prefer attached receipts. Otherwise typeset a text-only copy of the current message."""
    if len(content) > _MAX_BYTES:
        return []
    try:
        message = BytesParser(policy=policy.default).parsebytes(content)
        if not message.keys():
            return []
        documents = []
        seen = set()
        for part in message.iter_attachments():
            ext = _EXTENSIONS.get(part.get_content_type())
            if not ext or (part.get_content_disposition() != "attachment" and ext != "pdf"):
                continue
            data = part.get_payload(decode=True)
            if not data or (digest := sha256(data).digest()) in seen:
                continue
            seen.add(digest)
            # Supplied filenames can contain drive letters, traversal and device names.
            documents.append((f"email-attachment-{len(documents) + 1}.{ext}", data))
        if documents:
            return documents if len(documents) <= 24 else []
        body = message.get_body(preferencelist=("plain", "html"))
        if body is None or not isinstance(text := body.get_content(), str) or len(text) > 512_000:
            return []
        if body.get_content_type() == "text/html":
            parser = _Text()
            parser.feed(text)
            parser.close()
            text = "".join(parser.parts)
        lines = []
        for raw in text.splitlines():
            line = " ".join(raw.split())
            if re.match(r"^(?:>|-{2,} ?Original Message|On .+ wrote:$)", line, re.I):
                break
            if line:
                lines.append(line)
        if not lines or sum(map(len, lines)) > 32000:
            return []
        return [("email-receipt.pdf", PDF_RENDERER.submit(_body_pdf, lines).result())]
    except (MessageError, LookupError, ValueError, RuntimeError, UnicodeError):
        return []
