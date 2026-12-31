"""llms.txt and llms-full.txt: the documentation for a coding assistant.

    python scripts/llms.py                writes docs/llms.txt
    python scripts/llms.py --check        fails if docs/llms.txt is not what would be written
    python scripts/llms.py --site _site   adds to a built site: each page as .md, llms.txt and llms-full.txt

The pages and their order are the sidebar of docs/_layouts/default.html. docs/llms.txt is committed; a test
runs the check. llms-full.txt is every page in one file: the site build writes it, it is not committed.
"""

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

DOCS = Path(__file__).resolve().parent.parent / "docs"
SITE = "https://pavlovt.github.io/novel-review/"
NAME = "novel-review"

FRONT_MATTER = re.compile(r"\A---\n(.*?\n)??---\n+", re.DOTALL)


def read(file: str) -> str:
    return (DOCS / file).read_text(encoding="utf-8")


def markdown_of(file: str) -> str:
    return FRONT_MATTER.sub("", read(file))


def plain(markdown: str) -> str:
    """Markdown as one line of plain text."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\*\*|`", "", text)
    return " ".join(text.split())


def first_paragraph(markdown: str) -> str:
    """The first block of a page that is prose: not a heading, image, list, quote, table or code."""
    for block in re.split(r"\n\s*\n", markdown):
        if block.strip() and not re.match(r"\s*(#|>|\||<|```|[-*+] |\d+\. |!\[)", block):
            return plain(block)
    return ""


def description(file: str) -> str:
    front = FRONT_MATTER.match(read(file))
    given = re.search(r"^description:\s*(.+)$", (front and front[1]) or "", re.MULTILINE)
    if given:
        return re.sub(r"""^(["'])(.*)\1$""", r"\2", given[1])
    sentence = re.split(r"(?<=[.!?])\s+(?=[A-Z])", first_paragraph(markdown_of(file)))[0]
    return re.sub(r":$", ".", sentence)


def sections() -> list[tuple[str, list[tuple[str, str, str]]]]:
    """The sidebar of the layout, as (section, [(title, file, url)]): the order of everything made from the docs."""
    nav = re.search(
        r'<nav class="docs-side"[^>]*>(.*?)</nav>', read("_layouts/default.html"), re.DOTALL
    )
    if not nav:
        raise SystemExit('docs/_layouts/default.html: no <nav class="docs-side">')
    found: list[tuple[str, list[tuple[str, str, str]]]] = []
    entry = r'<p>(.*?)</p>|<a href="\{\{ site\.baseurl \}\}/([^"]*)"[^>]*>(.*?)</a>'
    for match in re.finditer(entry, nav[1]):
        section, path, title = match.groups()
        if section:
            found.append((section, []))
        else:
            name = path.rstrip("/") or "index"
            found[-1][1].append((title, f"{name}.md", f"{SITE}{name}.md"))
    return found


def pages() -> list[tuple[str, str, str]]:
    return [page for _, listed in sections() for page in listed]


def head() -> str:
    return f"# {NAME}\n\n> {first_paragraph(markdown_of('index.md'))}\n\n"


def llms_txt() -> str:
    lists = []
    for section, listed in sections():
        lines = "\n".join(f"- [{title}]({url}): {description(file)}" for title, file, url in listed)
        lists.append(f"## {section}\n\n{lines}\n")
    return head() + "\n".join(lists)


def absolute(markdown: str, url: str) -> str:
    """Links made absolute, so that a page makes sense on its own in the long file. A link with an anchor
    goes to the page of the site, without one to the file itself. Code is left as it is."""

    def link(match: re.Match[str]) -> str:
        target = urlsplit(urljoin(url, match[1]))
        if target.fragment:
            target = target._replace(path=re.sub(r"(/index)?\.md$", "/", target.path))
        return f"]({urlunsplit(target)})"

    parts = re.split(r"(^```[\s\S]*?^```)", markdown, flags=re.MULTILINE)
    return "".join(
        part if i % 2 else re.sub(r"\]\((?![a-z]+:)([^)\s]+)\)", link, part)
        for i, part in enumerate(parts)
    )


def llms_full_txt() -> str:
    whole = []
    for title, file, url in pages():
        markdown = absolute(markdown_of(file), url)
        if not markdown.startswith("# "):
            markdown = f"# {title}\n\n{markdown}"
        heading, rest = markdown.split("\n", 1)
        whole.append(f"---\n\n{heading}\n\nURL: {url}\n{rest}")
    return head() + "\n".join(whole)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Write docs/llms.txt, or add the assistants' files to a site."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail if docs/llms.txt is out of date")
    mode.add_argument("--site", type=Path, help="a built site to add the Markdown files to")
    args = parser.parse_args()
    if args.check:
        if read("llms.txt") != llms_txt():
            sys.exit("docs/llms.txt is not what would be written. Run `python scripts/llms.py`.")
    elif args.site:
        for _, file, _ in pages():
            write(args.site / file, markdown_of(file))
        write(args.site / "llms.txt", llms_txt())
        write(args.site / "llms-full.txt", llms_full_txt())
    else:
        write(DOCS / "llms.txt", llms_txt())


if __name__ == "__main__":
    main()
