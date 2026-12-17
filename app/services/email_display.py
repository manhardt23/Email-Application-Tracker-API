"""Plain text for the review panel.

The inbox check stores extracted text on ``emails.body``. A row can still
hold HTML. This returns that stored text with scripts, styles, and remote
images removed, or the original text when it is not HTML.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

_HTML_TAG = re.compile(r"<\s*/?\s*[a-zA-Z!][^>]*>", re.DOTALL)

# Tags whose text or attributes must not reach the page. Images and other
# media are dropped so a stored message cannot load a remote URL.
_DROP = (
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "link",
    "meta",
    "base",
    "img",
    "picture",
    "source",
    "video",
    "audio",
    "svg",
    "math",
    "noscript",
    "template",
)


def stored_email_text(body: str | None) -> str | None:
    """Stored body, or the stored snippet, as text. ``None`` when nothing is kept."""
    if body is None:
        return None
    text = body.strip()
    if not text:
        return None
    if _HTML_TAG.search(text) is None:
        return text
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup.find_all(_DROP):
        tag.decompose()
    rendered = soup.get_text(separator="\n")
    rendered = re.sub(r"[ \t]+\n", "\n", rendered)
    rendered = re.sub(r"\n{3,}", "\n\n", rendered)
    rendered = re.sub(r"[ \t]{2,}", " ", rendered)
    rendered = rendered.strip()
    return rendered or None
