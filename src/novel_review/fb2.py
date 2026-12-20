"""FB2 parsing, FB2-to-EPUB conversion, shared EPUB building, and chapter extraction.

Used for Russian sources that serve FB2/ZIP files (e.g. fb2.top) or expose reader chapters
without a pre-built EPUB. Generated EPUBs name chapter files ``chapter_00001.xhtml`` etc. so
``engine.epub_chapter_count`` counts them directly.
"""
from __future__ import annotations

import base64
import html as html_lib
import io
import re
import uuid
import zipfile
from pathlib import Path
from urllib.parse import unquote
from xml.sax.saxutils import escape as xml_escape

from lxml import etree

from .engine import Chapter, NovelInfo

MAX_BOOK_BYTES = 200 * 1024 * 1024
# Parsed XML takes ~8-10x its size in memory: an FB2 (or the XHTML read from one EPUB) above
# this is refused rather than parsed.
MAX_XML_BYTES = 50 * 1024 * 1024

_TRIAL_MARKERS = (
    "litres_trial_promo",
    "конец ознакомительного фрагмента",
    "предоставлен ооо «литрес»",
    'предоставлен ооо "литрес"',
)

_FB2_END_RE = re.compile(rb"</(?:[\w.-]+:)?FictionBook\s*>")
_XML_DECL_ENC_RE = re.compile(rb'encoding=["\']([^"\']+)["\']', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


class Fb2Error(RuntimeError):
    """An FB2 or EPUB file could not be parsed or converted."""


class TrialFragmentError(Fb2Error):
    """The file is a LitRes or publisher preview excerpt rather than a complete book."""


def is_valid_epub(data: bytes) -> bool:
    """Return True when ``data`` is a zip archive containing ``META-INF/container.xml``."""
    if not data or not data.startswith(b"PK"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "META-INF/container.xml" in z.namelist()
    except (zipfile.BadZipFile, OSError):
        return False


def is_trial_fragment(text: str) -> bool:
    """Return True when ``text`` contains known LitRes trial/preview markers."""
    low = (text or "").casefold()
    return any(m in low for m in _TRIAL_MARKERS)


def _local(tag) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _attr_local(el, name: str) -> str:
    for k, v in el.attrib.items():
        if _local(k) == name:
            return v
    return ""


def _plain(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _inline_xhtml(el) -> str:
    parts: list[str] = []
    if el.text:
        parts.append(xml_escape(el.text))
    for child in el:
        if not isinstance(child.tag, str):   # a comment or processing instruction: not text
            if child.tail:
                parts.append(xml_escape(child.tail))
            continue
        tag = _local(child.tag)
        inner = _inline_xhtml(child)
        if tag == "emphasis":
            parts.append(f"<em>{inner}</em>")
        elif tag == "strong":
            parts.append(f"<strong>{inner}</strong>")
        elif tag == "strikethrough":
            parts.append(f"<del>{inner}</del>")
        elif tag == "sup":
            parts.append(f"<sup>{inner}</sup>")
        elif tag == "sub":
            parts.append(f"<sub>{inner}</sub>")
        elif tag == "code":
            parts.append(f"<code>{inner}</code>")
        elif tag == "a":
            href = _attr_local(child, "href")
            if href and not href.startswith("#"):
                parts.append(f'<a href="{xml_escape(href, {chr(34): "&quot;"})}">{inner}</a>')
            else:
                parts.append(inner)
        else:
            parts.append(inner)
        if child.tail:
            parts.append(xml_escape(child.tail))
    return "".join(parts)


def _render_block(el) -> str:
    if not isinstance(el.tag, str):   # a comment or processing instruction
        return ""
    tag = _local(el.tag)
    if tag == "p":
        return f"<p>{_inline_xhtml(el)}</p>"
    if tag == "subtitle":
        return f"<h3>{_inline_xhtml(el)}</h3>"
    if tag == "title":
        inner = " ".join(_plain(c) for c in el if _local(c.tag) == "p") or _plain(el)
        return f"<h2>{xml_escape(inner)}</h2>" if inner else ""
    if tag == "empty-line":
        return "<br/>"
    if tag == "epigraph":
        body = "\n".join(filter(None, (_render_block(c) for c in el)))
        return f'<blockquote class="epigraph">{body}</blockquote>' if body else ""
    if tag == "cite":
        body = "\n".join(filter(None, (_render_block(c) for c in el)))
        return f"<blockquote>{body}</blockquote>" if body else ""
    if tag == "poem":
        body = "\n".join(filter(None, (_render_block(c) for c in el)))
        return f'<div class="poem">{body}</div>' if body else ""
    if tag == "stanza":
        lines = [f"<p>{_inline_xhtml(c)}</p>" if _local(c.tag) == "v" else _render_block(c)
                 for c in el]
        body = "\n".join(filter(None, lines))
        return f'<div class="stanza">{body}</div>' if body else ""
    if tag == "v":
        return f"<p>{_inline_xhtml(el)}</p>"
    if tag == "text-author":
        return f'<p class="text-author"><em>{_inline_xhtml(el)}</em></p>'
    if tag == "table":
        rows = []
        for tr in el:
            if _local(tr.tag) == "tr":
                cells = [f"<td>{_inline_xhtml(td)}</td>" for td in tr]
                rows.append("<tr>" + "".join(cells) + "</tr>")
        return "<table>" + "".join(rows) + "</table>" if rows else ""
    if tag == "annotation":
        return "\n".join(filter(None, (_render_block(c) for c in el)))
    return f"<p>{_inline_xhtml(el)}</p>" if _plain(el) else ""


def _section_title(el) -> str:
    for child in el:
        if _local(child.tag) == "title":
            parts = [_plain(p) for p in child if _local(p.tag) in ("p", "subtitle")]
            title = " — ".join(p for p in parts if p) or _plain(child)
            if title:
                return title
    return ""


def _collect_sections(el, out: list[tuple[str, str]], parent_title: str = "") -> None:
    title = _section_title(el)
    full_title = f"{parent_title} / {title}" if (parent_title and title) else (title or parent_title)
    child_sections = [c for c in el if _local(c.tag) == "section"]
    intro_blocks: list[str] = []
    for child in el:
        tag = _local(child.tag)
        if tag in ("section", "title"):
            continue
        rendered = _render_block(child)
        if rendered:
            intro_blocks.append(rendered)
    if child_sections:
        if intro_blocks:
            body = "\n".join(intro_blocks)
            if _plain_text(body):
                out.append((full_title or f"Глава {len(out) + 1}", body))
        for sec in child_sections:
            _collect_sections(sec, out, full_title)
    elif intro_blocks:
        body = "\n".join(intro_blocks)
        if _plain_text(body):
            out.append((full_title or f"Глава {len(out) + 1}", body))


def _plain_text(xhtml_fragment: str) -> str:
    t = re.sub(r"</(?:p|div|h[1-6]|blockquote|tr)>|<br\s*/?>", "\n", xhtml_fragment, flags=re.IGNORECASE)
    return html_lib.unescape(_TAG_RE.sub("", t)).strip()


def _text_to_xhtml(body: str, xhtml: bool = False) -> str:
    """Turn plain text into escaped XHTML paragraphs, one per line. With `xhtml` the body is
    XHTML this module rendered itself (an FB2 conversion) and is kept as it is; scraped text
    never is, whatever it looks like."""
    if not body:
        return "<p></p>"
    if xhtml:
        return body
    paras = [p.strip() for p in re.split(r"\r?\n\s*\r?\n|\r?\n", body) if p.strip()]
    if not paras:
        return f"<p>{xml_escape(body.strip())}</p>"
    return "\n".join(f"<p>{xml_escape(p)}</p>" for p in paras)


def _read_member(z: zipfile.ZipFile, name: str, limit: int | None = None) -> bytes:
    """One archive member, refused when its declared or its actual size is over `limit`
    (``MAX_XML_BYTES`` by default; no more than `limit` + 1 bytes are ever decompressed)."""
    limit = limit or MAX_XML_BYTES
    info = z.getinfo(name)
    if info.file_size > limit:
        raise Fb2Error(f"{name} exceeds the {limit // (1024 * 1024)} MB limit")
    with z.open(info) as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise Fb2Error(f"{name} exceeds the {limit // (1024 * 1024)} MB limit")
    return raw


def _unpack_fb2_bytes(data: bytes) -> bytes:
    """Return raw FB2 XML bytes from either a plain ``.fb2`` file or a ``.fb2.zip`` archive."""
    if not data:
        raise Fb2Error("empty FB2 data")
    if data.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                candidates = [n for n in z.namelist() if n.lower().endswith(".fb2") and not n.endswith("/")]
                if not candidates:
                    raise Fb2Error("ZIP archive contains no .fb2 file")
                return _read_member(z, candidates[0])
        except Fb2Error:
            raise
        except Exception as e:  # corrupt, encrypted or odd archives alike
            raise Fb2Error(f"unreadable FB2 zip archive: {e}") from e
    if len(data) > MAX_XML_BYTES:
        raise Fb2Error(f"FB2 file exceeds the {MAX_XML_BYTES // (1024 * 1024)} MB limit")
    return data


def _decode_fb2_xml(raw: bytes) -> tuple[str, bytes]:
    """Detect declared encoding and return ``(decoded_text, utf8_bytes_or_raw)`` for trial checks."""
    enc = "utf-8"
    m = _XML_DECL_ENC_RE.search(raw[:400])
    if m:
        enc = m.group(1).decode("ascii", "ignore").strip().lower()
    if enc in ("win-1251", "windows1251"):
        enc = "cp1251"
    try:
        text = raw.decode(enc)
        return text, text.encode("utf-8") if enc != "utf-8" else raw
    except (LookupError, UnicodeDecodeError):
        for fallback in ("utf-8", "cp1251", "latin-1"):
            try:
                text = raw.decode(fallback)
                return text, text.encode("utf-8")
            except UnicodeDecodeError:
                continue
        text = raw.decode("utf-8", "replace")
        return text, text.encode("utf-8")


def _parse_cover(root, title_info) -> tuple[bytes, str] | None:
    if title_info is None:
        return None
    img = None
    for el in title_info:
        if _local(el.tag) == "coverpage":
            for child in el:
                if _local(child.tag) == "image":
                    img = child
                    break
    if img is None:
        return None
    href = _attr_local(img, "href").lstrip("#")
    if not href:
        return None
    for el in root:
        if _local(el.tag) == "binary" and el.get("id") == href:
            ctype = (el.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
            if ctype not in ("image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp"):
                ctype = "image/jpeg"
            if ctype == "image/jpg":
                ctype = "image/jpeg"
            raw_b64 = (el.text or "").strip()
            if not raw_b64:
                return None
            try:
                return base64.b64decode(raw_b64), ctype
            except (ValueError, base64.binascii.Error):
                return None
    return None


def parse_fb2(data: bytes) -> dict:
    """Parse raw ``.fb2`` or ``.fb2.zip`` bytes into metadata, chapters, cover, and text length.

    Raises ``TrialFragmentError`` if LitRes/preview markers are detected, and ``Fb2Error`` for
    any file that cannot be read whole: a cut-off file (one that never closes its root
    element) is not taken for a complete book even though the XML parser could recover it.
    """
    try:
        return _parse_fb2(data)
    except Fb2Error:
        raise
    except Exception as e:  # e.g. RecursionError on absurdly deep nesting
        raise Fb2Error(f"unreadable FB2 file: {e!r}") from e


def _parse_fb2(data: bytes) -> dict:
    raw = _unpack_fb2_bytes(data)
    text, utf8_bytes = _decode_fb2_xml(raw)
    if is_trial_fragment(text):
        raise TrialFragmentError("FB2 file is a LitRes trial fragment, not a full book")
    if not _FB2_END_RE.search(utf8_bytes[-65536:]):
        raise Fb2Error("FB2 file is cut off (no closing </FictionBook>): not a complete book")
    # Strip XML encoding declaration because we already decoded to UTF-8 bytes
    xml_bytes = re.sub(rb'encoding=["\'][^"\']+["\']', b'encoding="utf-8"', utf8_bytes, count=1)
    # no huge_tree: libxml2's own depth and node-size limits stay on (the size cap is ours)
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as e:
        raise Fb2Error(f"invalid FB2 XML: {e}") from e
    if root is None:
        raise Fb2Error("empty FB2 XML document")

    title = ""
    authors: list[str] = []
    language = "ru"
    annotation = ""
    title_info = None

    for desc in root:
        if _local(desc.tag) != "description":
            continue
        for ti in desc:
            if _local(ti.tag) != "title-info":
                continue
            title_info = ti
            for child in ti:
                tag = _local(child.tag)
                if tag == "book-title":
                    title = _plain(child)
                elif tag == "author":
                    parts = []
                    for sub_tag in ("first-name", "middle-name", "last-name"):
                        sub = next((c for c in child if _local(c.tag) == sub_tag), None)
                        if sub is not None and _plain(sub):
                            parts.append(_plain(sub))
                    name = " ".join(parts)
                    if not name:
                        nick = next((c for c in child if _local(c.tag) == "nickname"), None)
                        if nick is not None:
                            name = _plain(nick)
                    if name:
                        authors.append(name)
                elif tag == "lang" and _plain(child):
                    language = _plain(child).lower()
                elif tag == "annotation":
                    annotation = _plain(child)
            break

    bodies = [el for el in root if _local(el.tag) == "body"]
    main_bodies = [b for b in bodies if (b.get("name") or "").lower() not in ("notes", "comments")]
    chosen = main_bodies or bodies
    chapters: list[tuple[str, str]] = []
    for body in chosen:
        sections = [c for c in body if _local(c.tag) == "section"]
        if sections:
            for sec in sections:
                _collect_sections(sec, chapters)
        else:
            blocks = [b for c in body if _local(c.tag) != "title" and (b := _render_block(c))]
            if blocks:
                xhtml = "\n".join(blocks)
                if _plain_text(xhtml):
                    chapters.append((_section_title(body) or title or "Глава 1", xhtml))

    text_length = sum(len(_plain_text(body)) for _, body in chapters)
    cover = _parse_cover(root, title_info)
    return {
        "title": title,
        "author": ", ".join(authors),
        "language": language or "ru",
        "annotation": annotation,
        "chapters": chapters,
        "cover": cover,
        "text_length": text_length,
    }


_CSS = """body { font-family: serif; line-height: 1.45; margin: 1em; }
h1, h2, h3 { text-align: center; margin: 1em 0 0.6em; }
p { text-indent: 1.2em; margin: 0.3em 0; }
blockquote.epigraph { font-style: italic; margin: 0.8em 2em; text-align: right; }
div.poem { margin: 0.8em 2em; }
div.stanza { margin: 0.5em 0; }
div.stanza p { text-indent: 0; margin: 0.1em 0; }
p.text-author { text-align: right; text-indent: 0; }
"""


def _cover_ext(media_type: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
    }.get(media_type, "jpg")


def build_epub(
    title: str,
    author: str,
    chapters: list[tuple[str, str]],
    out_path: str | Path,
    *,
    language: str = "ru",
    description: str = "",
    cover: tuple[bytes, str] | None = None,
    xhtml: bool = False,
) -> Path:
    """Write a valid EPUB 3/2-compatible archive containing ``chapters`` to ``out_path``.

    Chapter bodies are plain text (escaped, a paragraph per line) unless ``xhtml`` says they
    are XHTML rendered by ``parse_fb2``.
    """
    if not chapters:
        raise Fb2Error("cannot build EPUB with no chapters")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    book_id = f"urn:uuid:{uuid.uuid4()}"
    safe_title = xml_escape(title or "Untitled")
    safe_author = xml_escape(author or "Unknown")
    safe_lang = xml_escape(language or "ru")
    safe_desc = xml_escape(description) if description else ""

    manifest_items = [
        '<item id="style" href="style.css" media-type="text/css"/>',
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    spine_items: list[str] = []
    ncx_points: list[str] = []
    nav_links: list[str] = []
    chapter_files: list[tuple[str, bytes]] = []

    cover_meta = ""
    cover_file: tuple[str, bytes] | None = None
    if cover is not None:
        cover_bytes, cover_type = cover
        ext = _cover_ext(cover_type)
        cover_name = f"cover.{ext}"
        manifest_items.append(
            f'<item id="cover-image" href="{cover_name}" media-type="{xml_escape(cover_type)}" '
            'properties="cover-image"/>'
        )
        cover_meta = '<meta name="cover" content="cover-image"/>'
        cover_file = (f"OEBPS/{cover_name}", cover_bytes)

    for idx, (ch_title, ch_body) in enumerate(chapters, 1):
        fname = f"chapter_{idx:05d}.xhtml"
        cid = f"ch{idx:05d}"
        display_title = ch_title.strip() if ch_title and ch_title.strip() else f"Глава {idx}"
        safe_ch_title = xml_escape(display_title)
        body_xhtml = _text_to_xhtml(ch_body, xhtml)
        xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{safe_lang}" lang="{safe_lang}">\n'
            f'<head><meta charset="utf-8"/><title>{safe_ch_title}</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            f'<body>\n<h2>{safe_ch_title}</h2>\n{body_xhtml}\n</body></html>\n'
        )
        chapter_files.append((f"OEBPS/{fname}", xhtml.encode("utf-8")))
        manifest_items.append(f'<item id="{cid}" href="{fname}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{cid}"/>')
        ncx_points.append(
            f'<navPoint id="np{idx}" playOrder="{idx}">'
            f'<navLabel><text>{safe_ch_title}</text></navLabel>'
            f'<content src="{fname}"/></navPoint>'
        )
        nav_links.append(f'<li><a href="{fname}">{safe_ch_title}</a></li>')

    container_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        b'  <rootfiles>\n'
        b'    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        b'  </rootfiles>\n'
        b'</container>\n'
    )

    desc_tag = f"<dc:description>{safe_desc}</dc:description>" if safe_desc else ""
    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="bookid">{xml_escape(book_id)}</dc:identifier>\n'
        f'    <dc:title>{safe_title}</dc:title>\n'
        f'    <dc:creator>{safe_author}</dc:creator>\n'
        f'    <dc:language>{safe_lang}</dc:language>\n'
        f'    {desc_tag}\n'
        f'    {cover_meta}\n'
        '  </metadata>\n'
        '  <manifest>\n    ' + "\n    ".join(manifest_items) + '\n  </manifest>\n'
        '  <spine toc="ncx">\n    ' + "\n    ".join(spine_items) + '\n  </spine>\n'
        '</package>\n'
    ).encode("utf-8")

    toc_ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '  <head>\n'
        f'    <meta name="dtb:uid" content="{xml_escape(book_id)}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '  </head>\n'
        f'  <docTitle><text>{safe_title}</text></docTitle>\n'
        '  <navMap>\n    ' + "\n    ".join(ncx_points) + '\n  </navMap>\n'
        '</ncx>\n'
    ).encode("utf-8")

    nav_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{safe_lang}" lang="{safe_lang}">\n'
        f'<head><meta charset="utf-8"/><title>{safe_title}</title></head>\n'
        '<body><nav epub:type="toc" id="toc"><h1>Содержание</h1><ol>\n'
        + "\n".join(nav_links)
        + '\n</ol></nav></body></html>\n'
    ).encode("utf-8")

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        # EPUB spec: mimetype must be first and uncompressed
        z.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container_xml)
        z.writestr("OEBPS/style.css", _CSS.encode("utf-8"))
        z.writestr("OEBPS/content.opf", content_opf)
        z.writestr("OEBPS/toc.ncx", toc_ncx)
        z.writestr("OEBPS/nav.xhtml", nav_xhtml)
        if cover_file is not None:
            z.writestr(cover_file[0], cover_file[1])
        for name, content in chapter_files:
            z.writestr(name, content)

    if not is_valid_epub(out.read_bytes()):
        out.unlink(missing_ok=True)
        raise Fb2Error(f"generated EPUB failed validation: {out}")
    return out


def fb2_to_epub(
    data: bytes,
    out_path: str | Path,
    *,
    fallback_title: str = "",
    fallback_author: str = "",
) -> Path:
    """Parse ``data`` (raw ``.fb2`` or ``.fb2.zip``) and write a valid EPUB to ``out_path``."""
    parsed = parse_fb2(data)
    if not parsed["chapters"] or not parsed["text_length"]:
        raise Fb2Error("FB2 contains no readable chapters")
    return build_epub(
        parsed["title"] or fallback_title or "Untitled",
        parsed["author"] or fallback_author or "Unknown",
        parsed["chapters"],
        out_path,
        language=parsed["language"] or "ru",
        description=parsed["annotation"],
        cover=parsed["cover"],
        xhtml=True,
    )


def _slice_chapters(chapters: list[Chapter], first: int, last: int) -> list[Chapter]:
    picked: list[Chapter] = []
    if first > 0:
        picked.extend(chapters[:first])
    if last > 0:
        picked.extend(chapters[-last:])
    seen: set[int] = set()
    return [c for c in picked if not (c.serial in seen or seen.add(c.serial))]


def extract_fb2_chapters(
    data: bytes,
    first: int = 3,
    last: int = 1,
    url: str = "",
) -> tuple[NovelInfo, list[Chapter]]:
    """Extract ``first`` + ``last`` chapters from raw ``.fb2`` or ``.fb2.zip`` bytes."""
    parsed = parse_fb2(data)
    chapters = [
        Chapter(i, ch_title, url, ch_body)
        for i, (ch_title, ch_body) in enumerate(parsed["chapters"], 1)
    ]
    info = NovelInfo(
        title=parsed["title"],
        url=url,
        authors=parsed["author"],
        synopsis=parsed["annotation"],
        language=parsed["language"],
        chapter_count=len(chapters),
    )
    return info, _slice_chapters(chapters, first, last)


def _resolve_zip_path(base_dir: str, href: str) -> str:
    clean = unquote(href.split("#", 1)[0])   # an OPF writes 'Glava%201.xhtml' for 'Glava 1.xhtml'
    parts = [p for p in (base_dir.split("/") if base_dir else []) if p]
    for seg in clean.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts)


_EPUB_META_LIMIT = 5 * 1024 * 1024   # container.xml and the OPF


def _epub_meta(z: zipfile.ZipFile) -> tuple[dict, list[str]]:
    """The OPF metadata and the archive paths of the spine's text documents, in order."""
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True)
    names = set(z.namelist())
    container = etree.fromstring(_read_member(z, "META-INF/container.xml", _EPUB_META_LIMIT), parser=parser)
    opf_path = ""
    for el in container.iter():
        if _local(el.tag) == "rootfile" and el.get("full-path"):
            opf_path = el.get("full-path")
            break
    if not opf_path or opf_path not in names:
        raise Fb2Error("EPUB container.xml has no valid OPF path")
    opf_dir = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""
    opf = etree.fromstring(_read_member(z, opf_path, _EPUB_META_LIMIT), parser=parser)

    meta = {"title": "", "creator": "", "language": "", "description": ""}
    manifest: dict[str, tuple[str, str]] = {}
    spine_ids: list[str] = []
    for el in opf.iter():
        tag = _local(el.tag)
        if tag in meta and not meta[tag]:
            meta[tag] = _plain(el)
        elif tag == "item" and el.get("id") and el.get("href"):
            manifest[el.get("id")] = (el.get("href"), el.get("media-type") or "")
        elif tag == "itemref" and el.get("idref"):
            spine_ids.append(el.get("idref"))

    paths: list[str] = []
    for sid in spine_ids:
        entry = manifest.get(sid)
        if not entry:
            continue
        href, mtype = entry
        if mtype and "html" not in mtype.lower():
            continue
        low_href = href.lower()
        if any(skip in low_href for skip in ("nav.xhtml", "toc.xhtml", "cover.xhtml")):
            continue
        full = _resolve_zip_path(opf_dir, href)
        if full in names:
            paths.append(full)
    return meta, paths


def _epub_document(raw: bytes) -> tuple[str, str]:
    """``(chapter title, body XHTML)`` of one spine document."""
    raw_html = raw.decode("utf-8", "replace")
    if is_trial_fragment(raw_html):
        raise TrialFragmentError("EPUB is a LitRes trial fragment, not a full book")
    m_body = re.search(r"<body[^>]*>(.*)</body>", raw_html, re.IGNORECASE | re.DOTALL)
    body_html = m_body.group(1).strip() if m_body else raw_html
    m_title = re.search(r"<h[12][^>]*>(.*?)</h[12]>", body_html, re.IGNORECASE | re.DOTALL)
    ch_title = html_lib.unescape(_TAG_RE.sub("", m_title.group(1))).strip() if m_title else ""
    return ch_title, body_html


def _epub_chapters(z: zipfile.ZipFile, paths: list[str]) -> list[tuple[str, str, int]]:
    """``(title, archive path, text length)`` of the book's chapters. Each document is read on
    its own and let go (only the chapters a sample needs are read again), within a total
    budget, so a large or hostile archive cannot fill the memory."""
    budget = MAX_BOOK_BYTES
    found: list[tuple[str, str, int]] = []
    for full in paths:
        raw = _read_member(z, full)
        budget -= len(raw)
        if budget < 0:
            raise Fb2Error(f"EPUB text exceeds {MAX_BOOK_BYTES // (1024 * 1024)} MB")
        ch_title, body_html = _epub_document(raw)
        found.append((ch_title, full, len(_plain_text(body_html))))
    # Drop tiny front-matter pages when substantial chapters exist
    substantial = [c for c in found if c[2] >= 200]
    return substantial if substantial else found


def _open_epub(data: bytes) -> zipfile.ZipFile:
    if not is_valid_epub(data):
        raise Fb2Error("data is not a valid EPUB archive")
    return zipfile.ZipFile(io.BytesIO(data))


def epub_stats(data: bytes) -> dict:
    """Title, author, chapter count and text length of an EPUB (``Fb2Error`` if unreadable,
    ``TrialFragmentError`` for a LitRes excerpt)."""
    try:
        with _open_epub(data) as z:
            meta, paths = _epub_meta(z)
            chapters = _epub_chapters(z, paths)
    except Fb2Error:
        raise
    except Exception as e:  # corrupt, encrypted or odd archives alike
        raise Fb2Error(f"unreadable EPUB: {e!r}") from e
    return {"title": meta["title"], "author": meta["creator"], "chapters": len(chapters),
            "text_length": sum(n for _, _, n in chapters)}


def extract_epub_chapters(
    data: bytes,
    first: int = 3,
    last: int = 1,
    url: str = "",
) -> tuple[NovelInfo, list[Chapter]]:
    """Extract ``first`` + ``last`` chapters from an EPUB archive in spine order."""
    try:
        with _open_epub(data) as z:
            meta, paths = _epub_meta(z)
            found = _epub_chapters(z, paths)
            listed = [Chapter(i, ch_title or f"Глава {i}", url, full)
                      for i, (ch_title, full, _) in enumerate(found, 1)]
            picked = _slice_chapters(listed, first, last)
            for ch in picked:   # .html held the archive path until now
                ch.html = _epub_document(_read_member(z, ch.html))[1]
    except Fb2Error:
        raise
    except Exception as e:  # corrupt, encrypted or odd archives alike
        raise Fb2Error(f"unreadable EPUB: {e!r}") from e

    info = NovelInfo(
        title=meta["title"],
        url=url,
        authors=meta["creator"],
        synopsis=meta["description"],
        language=meta["language"],
        chapter_count=len(listed),
    )
    return info, picked
