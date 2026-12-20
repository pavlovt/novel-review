"""Tests for fb2.py: FB2/FB2.ZIP parsing, trial-fragment rejection, EPUB building, and sampling."""
import base64
import io
import zipfile

import pytest

from novel_review import engine, fb2

_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

SAMPLE_FB2 = f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
  <description>
    <title-info>
      <author><first-name>Иван</first-name><last-name>Петров</last-name></author>
      <book-title>Путь Мага</book-title>
      <annotation><p>История о маге и драконе.</p></annotation>
      <lang>ru</lang>
      <coverpage><image l:href="#cover.png"/></coverpage>
    </title-info>
  </description>
  <body>
    <section>
      <title><p>Часть первая</p></title>
      <epigraph><p>Тьма всегда отступает перед светом.</p></epigraph>
      <section>
        <title><p>Глава 1</p></title>
        <p>Дождь стучал по крыше, а <strong>маг</strong> читал <emphasis>старый</emphasis> свиток.</p>
        <poem><stanza><v>Ветер дует с севера,</v><v>Звёзды гаснут в небе.</v></stanza></poem>
      </section>
      <section>
        <title><p>Глава 2</p></title>
        <p>Наутро караван вышел из города.</p>
      </section>
    </section>
    <section>
      <title><p>Глава 3</p></title>
      <p>Финал первой книги.</p>
    </section>
  </body>
  <body name="notes">
    <section><title><p>Примечания</p></title><p>Игнорировать.</p></section>
  </body>
  <binary id="cover.png" content-type="image/png">{base64.b64encode(_PNG_1PX).decode("ascii")}</binary>
</FictionBook>
""".encode()


def _zip_fb2(fb2_bytes: bytes, name: str = "book.fb2") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, fb2_bytes)
    return buf.getvalue()


def test_fb2_to_epub_utf8_nested_sections_and_cover(tmp_path):
    out = tmp_path / "book.epub"
    fb2.fb2_to_epub(SAMPLE_FB2, out)
    assert out.is_file()
    raw = out.read_bytes()
    assert fb2.is_valid_epub(raw)
    assert engine.epub_chapter_count(out) == 4

    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert names[0] == "mimetype"
        mi = z.getinfo("mimetype")
        assert mi.compress_type == zipfile.ZIP_STORED
        assert z.read("mimetype") == b"application/epub+zip"
        assert "OEBPS/content.opf" in names
        assert "OEBPS/toc.ncx" in names
        assert "OEBPS/nav.xhtml" in names
        assert "OEBPS/cover.png" in names
        assert z.read("OEBPS/cover.png") == _PNG_1PX
        intro = z.read("OEBPS/chapter_00001.xhtml").decode("utf-8")
        assert "Тьма всегда отступает" in intro
        ch1 = z.read("OEBPS/chapter_00002.xhtml").decode("utf-8")
        assert "<strong>маг</strong>" in ch1
        assert "<em>старый</em>" in ch1
        assert "Ветер дует с севера," in ch1
        assert "Примечания" not in "".join(z.read(n).decode("utf-8") for n in names if n.startswith("OEBPS/chapter_"))
        opf = z.read("OEBPS/content.opf").decode("utf-8")
        assert "Путь Мага" in opf and "Иван Петров" in opf


def test_fb2_cp1251_and_zip_archive(tmp_path):
    cp_xml = (
        '<?xml version="1.0" encoding="windows-1251"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        "<description><title-info><book-title>Звезда</book-title>"
        "<author><first-name>Анна</first-name><last-name>Смирнова</last-name></author>"
        "<lang>ru</lang></title-info></description>"
        "<body><section><title><p>Глава 1</p></title>"
        "<p>Текст на русском языке в старой кодировке.</p></section></body>"
        "</FictionBook>"
    ).encode("cp1251")
    out = tmp_path / "cp.epub"
    fb2.fb2_to_epub(_zip_fb2(cp_xml), out)
    assert fb2.is_valid_epub(out.read_bytes())
    assert engine.epub_chapter_count(out) == 1
    with zipfile.ZipFile(out) as z:
        assert "Звезда" in z.read("OEBPS/content.opf").decode("utf-8")
        assert "старой кодировке" in z.read("OEBPS/chapter_00001.xhtml").decode("utf-8")


@pytest.mark.parametrize("marker", [
    '<section id="litres_trial_promo"><p>Конец ознакомительного фрагмента.</p></section>',
    "<p>Текст предоставлен ООО «Литрес».</p>",
])
def test_fb2_rejects_litres_trial_fragments(tmp_path, marker):
    trial = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<FictionBook><description><title-info><book-title>Проба</book-title>"
        "</title-info></description><body><section><p>Глава 1</p></section>"
        f"{marker}</body></FictionBook>"
    ).encode()
    with pytest.raises(fb2.TrialFragmentError):
        fb2.fb2_to_epub(trial, tmp_path / "trial.epub")
    assert not (tmp_path / "trial.epub").exists()


def test_extract_fb2_and_epub_chapters_slice_first_and_last(tmp_path):
    chapters = [(f"Глава {i}", f"Абзац номер {i}. " * 40) for i in range(1, 6)]
    epub_path = tmp_path / "five.epub"
    fb2.build_epub("Пять глав", "Автор Тест", chapters, epub_path, language="ru")
    info, picked = fb2.extract_epub_chapters(epub_path.read_bytes(), first=2, last=1, url="https://x/book")
    assert info.title == "Пять глав" and info.authors == "Автор Тест"
    assert [c.serial for c in picked] == [1, 2, 5]

    info2, picked2 = fb2.extract_fb2_chapters(SAMPLE_FB2, first=1, last=1, url="https://fb2.top/x-1")
    assert info2.title == "Путь Мага" and info2.chapter_count == 4
    assert [c.serial for c in picked2] == [1, 4]
