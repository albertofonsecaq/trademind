"""
URL content extraction.
Fetches a URL and extracts the main readable text (article body) using readability-lxml.
Falls back to BeautifulSoup paragraph extraction if readability fails.

A link to a PDF or PowerPoint file — by its extension, or by the type its
response declares — is downloaded instead, under DOCUMENT_MAX_BYTES, and
returned as a LinkedDocument for the pipeline to read like a posted one (#162).
Only when the caller asks for documents: a source whose `document` filter is
off skips such a link, as before #162, without downloading it.

Returns None on fetch errors, other binary content, or non-HTML responses.
"""
from __future__ import annotations
import asyncio
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse

from app.core.config import settings
from app.services import document_service
from app.services.document_service import DocumentNotExtractable, FailureReason

log = logging.getLogger(__name__)

_TIMEOUT_S = 15
_MAX_CONTENT_BYTES = 2 * 1024 * 1024  # 2 MB
_MIN_TEXT_CHARS = 100   # discard pages with less meaningful text

# Not .pdf or .pptx: those are documents, downloaded and read (#162).
_SKIP_EXTENSIONS = {
    ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".zip", ".rar", ".tar", ".gz", ".mp4", ".mp3", ".jpg", ".jpeg",
    ".png", ".gif", ".svg", ".webp",
}
_SKIP_SCHEMES = {"mailto", "tg", "ftp"}


@dataclass(frozen=True)
class LinkedDocument:
    """
    A PDF or PowerPoint file a link points at, downloaded to a temp file at
    `path`. Whoever is handed one deletes the file.
    """
    path: str
    mime_type: str | None
    file_name: str


_DOCUMENT_EXTENSIONS = {".pdf", ".pptx"}


def _is_skippable(url: str, documents: bool) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme in _SKIP_SCHEMES:
            return True
        path = parsed.path.lower()
        skipped = _SKIP_EXTENSIONS if documents else _SKIP_EXTENSIONS | _DOCUMENT_EXTENSIONS
        return any(path.endswith(ext) for ext in skipped)
    except Exception:
        return True


_DOWNLOAD_CHUNK = 64 * 1024


def _extract_sync(url: str, documents: bool) -> dict | LinkedDocument | None:
    import requests

    if _is_skippable(url, documents):
        return None

    try:
        resp = requests.get(
            url,
            timeout=_TIMEOUT_S,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; TradeMind/1.0; +https://trademind.app)",
                "Accept": (
                    "text/html,application/xhtml+xml,"
                    f"{document_service.PDF_MIME},{document_service.PPTX_MIME}"
                ),
            },
            stream=True,
            allow_redirects=True,
        )
    except Exception as e:
        log.debug("URL fetch failed for %s: %s", url, e)
        return None

    with resp:
        content_type = resp.headers.get("content-type", "")
        is_page = "text/html" in content_type or "application/xhtml" in content_type
        if not is_page:
            name = _file_name(resp.url or url)
            # Not asked for documents: closed unread, as any other file is.
            if not documents or document_service.document_kind(content_type, name) is None:
                return None
            return _download(resp, name, content_type)

        try:
            # The raw stream is the body as sent: without decode_content a gzip page
            # was decoded as text byte for byte and stored as junk (#94).
            raw_bytes = resp.raw.read(_MAX_CONTENT_BYTES, decode_content=True)
            html = raw_bytes.decode("utf-8", errors="replace")
        except Exception as e:
            log.debug("URL fetch failed for %s: %s", url, e)
            return None

    # Try readability-lxml first (best article extraction)
    title, body = _readability_extract(html)
    if not body or len(body) < _MIN_TEXT_CHARS:
        title, body = _bs4_extract(html)
    if not body or len(body) < _MIN_TEXT_CHARS:
        return None

    return {"url": url, "title": title or url, "text": body[:8000]}


def _file_name(url: str) -> str:
    """The last segment of the link's path: what the file would be saved as."""
    try:
        return unquote(PurePosixPath(urlparse(url).path).name) or "document"
    except Exception:
        return "document"


def _download(resp, name: str, content_type: str) -> LinkedDocument:
    """
    The response's body in a temp file, or DocumentNotExtractable: too big if
    it announces, or turns out, to be over DOCUMENT_MAX_BYTES. The size is
    counted as it streams in, so a server that lies about it, or does not say,
    is stopped at the cap rather than trusted to the end.
    """
    limit = settings.DOCUMENT_MAX_BYTES
    try:
        announced = int(resp.headers.get("content-length") or 0)
    except ValueError:
        announced = 0
    if announced > limit:
        raise document_service.too_big(name, announced)

    fd, path = tempfile.mkstemp(prefix="trademind-link-", suffix=PurePosixPath(name).suffix)
    received = 0
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in resp.iter_content(_DOWNLOAD_CHUNK):
                received += len(chunk)
                if received > limit:
                    raise document_service.too_big(name, received)
                out.write(chunk)
    except DocumentNotExtractable:
        os.unlink(path)
        raise
    except Exception as e:
        os.unlink(path)
        # Known to be a document by now, so not dropped as an unreachable page
        # is: a failed message, retried, as a file cut short is (ADR 0012).
        raise DocumentNotExtractable(
            FailureReason.UNREADABLE,
            f"Document {name} could not be downloaded: {type(e).__name__}: {e}",
        ) from e
    return LinkedDocument(path=path, mime_type=content_type or None, file_name=name)


def _readability_extract(html: str) -> tuple[str, str]:
    try:
        from readability import Document
        doc = Document(html)
        title = doc.title() or ""
        # readability returns HTML — strip tags
        import re
        body = re.sub(r"<[^>]+>", " ", doc.summary())
        body = re.sub(r"\s+", " ", body).strip()
        return title, body
    except Exception:
        return "", ""


def _bs4_extract(html: str) -> tuple[str, str]:
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
            tag.decompose()
        title = soup.title.string.strip() if soup.title else ""
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p") if len(p.get_text()) > 40]
        body = " ".join(paragraphs)
        return title, body
    except Exception:
        return "", ""


# Binary decoded as text is mostly replacement characters and control bytes; an
# article in any language has next to none, so a tenth is far from both.
_GARBLED_SHARE = 0.10


def looks_garbled(text: str) -> bool:
    """True for a page's bytes read as text without decompressing them (#94, #97)."""
    if not text:
        return False
    junk = sum(1 for c in text if c == "\ufffd" or (c < " " and c not in "\t\n\r"))
    return junk / len(text) > _GARBLED_SHARE


async def extract(url: str, *, documents: bool = False) -> dict | LinkedDocument | None:
    """
    What a link holds: a page as {url, title, text}, or None for a link
    with nothing to read here.

    With `documents`, a link to a PDF or PowerPoint file is downloaded and
    handed back as a LinkedDocument, whose file the caller deletes; or it
    raises DocumentNotExtractable, too big or cut short. Without it, such a
    link is None like any other file.

    Runs the synchronous HTTP and parsing in a thread pool.
    """
    return await asyncio.get_event_loop().run_in_executor(None, _extract_sync, url, documents)


_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def is_youtube(url: str) -> bool:
    """
    Whether a link points anywhere on YouTube. No YouTube page has readable text
    worth keeping, so none is scraped — whether or not it is one video.
    """
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "youtu.be" or host in _YOUTUBE_HOSTS


def youtube_video_id(url: str) -> str | None:
    """
    The video id a link points at, or None if it is not a link to one video.

    A caller that finds an id here gets the video's transcript instead of
    scraping the page.
    """
    if not is_youtube(url):
        return None
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]

    if parsed.hostname.lower() == "youtu.be":
        candidate = parts[0] if parts else None
    elif parsed.path == "/watch":
        candidate = parse_qs(parsed.query).get("v", [None])[0]
    elif len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
        candidate = parts[1]
    else:
        candidate = None
    return candidate if candidate and _YOUTUBE_ID_RE.match(candidate) else None
