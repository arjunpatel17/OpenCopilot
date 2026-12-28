"""Shows Markdown in Telegram.

Agents write standard Markdown, which Telegram doesn't understand. ``render``
parses it and returns plain text plus the formatted ranges ("entities") that
Telegram's API takes. Unlike Telegram's own Markdown mode, this needs no special
escaping, isn't rejected over a stray symbol, and lets a long or half-written
reply be split without breaking its formatting.
"""

import logging
import re
import unicodedata
from array import array
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from telegram import MessageEntity
from telegram.constants import MessageLimit

logger = logging.getLogger(__name__)

_PARSER = MarkdownIt("commonmark").enable(["table", "strikethrough"])

_STYLES = {"strong": MessageEntity.BOLD, "em": MessageEntity.ITALIC, "s": MessageEntity.STRIKETHROUGH}
_CODE = (MessageEntity.CODE, MessageEntity.PRE)
_QUOTES = (MessageEntity.BLOCKQUOTE, MessageEntity.EXPANDABLE_BLOCKQUOTE)

# Blocks that Telegram draws across the whole width, so they can't be indented.
_FULL_WIDTH = ("fence", "code_block", "blockquote", "table")

# Longer quotes are folded; Telegram shows the first lines and expands on a tap.
_QUOTE_LINES = 5
_QUOTE_CHARS = 400

# Characters of a table that fit on a phone. Wider ones become a list.
_TABLE_WIDTH = 34

_TASK_BOXES = {"[ ] ": "☐", "[x] ": "☑", "[X] ": "☑"}
_WEB_LINK = re.compile(r"(https?|tg)://", re.IGNORECASE)

_HTML = re.compile(r"<!--.*?-->|<(/?)([a-z][a-z0-9]*)\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_HTML_STYLES = {
    "b": MessageEntity.BOLD, "strong": MessageEntity.BOLD, "i": MessageEntity.ITALIC, "em": MessageEntity.ITALIC,
    "u": MessageEntity.UNDERLINE, "ins": MessageEntity.UNDERLINE, "s": MessageEntity.STRIKETHROUGH,
    "del": MessageEntity.STRIKETHROUGH, "code": MessageEntity.CODE, "kbd": MessageEntity.CODE,
}
# Tags with nothing to show. Any other, such as <name>, isn't HTML but text.
_HTML_LAYOUT = {
    "a", "br", "center", "details", "div", "font", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "img", "li", "mark", "ol",
    "p", "picture", "pre", "small", "source", "span", "sub", "summary", "sup", "table", "tbody", "td", "th", "thead",
    "tr", "ul",
}


@dataclass(frozen=True)
class Message:
    """One Telegram message: its text and formatting."""

    text: str
    entities: tuple[MessageEntity, ...] = ()


def render(markdown: str, *, unfinished: bool = False) -> list[Message]:
    """Turn Markdown into Telegram messages, several if it is too long for one.

    ``unfinished`` is for a reply that is still being written.
    """
    if unfinished:
        markdown = _close_open_marks(markdown)
    try:
        writer = _Writer(re.split(r"\r\n?|\n", markdown))
        writer.blocks(SyntaxTreeNode(_PARSER.parse(markdown)).children)
        entities = sorted(writer.entities, key=lambda entity: (entity.offset, -entity.length))
        return list(_split(writer.text, entities))
    except Exception:
        # A reply without its formatting is better than none.
        logger.exception("Couldn't format a message for Telegram")
        return list(_split(_to_units(markdown), []))


def escape(text: str) -> str:
    """Plain text as Markdown that shows exactly that text."""
    text = re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text)
    # Leading spaces would make a code block.
    return re.sub(r"^[ \t]+", lambda spaces: "\u00a0" * len(spaces[0].expandtabs(4)), text, flags=re.MULTILINE)


def quote(text: str) -> str:
    """Plain text as a Markdown quote."""
    return "\n".join(f"> {line}" for line in escape(text).splitlines())


def code(text: str) -> str:
    """Plain text as Markdown inline code."""
    marks = "`" * (1 + max(map(len, re.findall("`+", text)), default=0))
    space = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{marks}{space}{text}{space}{marks}"


def link(text: str, url: str) -> str:
    """A Markdown link that shows plain text."""
    return f"[{escape(text)}](<{url}>)"


def _close_open_marks(markdown: str) -> str:
    """Close what the last line leaves open, so that its symbols don't show for a moment."""
    line = markdown[markdown.rfind("\n") + 1:]
    for mark in ("`", "**", "~~"):
        if line.count(mark) % 2:
            markdown = markdown.removesuffix(mark) if line.endswith(mark) else markdown.rstrip() + mark
    return markdown


# ========== Text with formatting ==========

# Telegram counts in UTF-16 units, where an emoji is two. Text is handled as a
# string with one character per unit, so that offsets are plain indexes.

def _to_units(text: str) -> str:
    if text.isascii():
        return text
    return "".join(map(chr, array("H", text.encode("utf-16", "surrogatepass"))[1:]))


def _from_units(units: str) -> str:
    return units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


class _Writer:
    """Writes parsed Markdown as text, noting which ranges are formatted."""

    def __init__(self, lines: list[str]) -> None:
        self.text = ""
        self.entities: list[MessageEntity] = []
        self._lines = lines  # of the Markdown, to follow its blank lines
        self._indent = ""
        self._open: set[str] = set()
        self._html: list[tuple[str, int]] = []

    def write(self, text: str) -> None:
        self.text += _to_units(text)

    def newline(self, *, blank: bool = False, indent: bool = True) -> None:
        self.write(("\n\n" if blank else "\n") + (self._indent if indent else ""))

    @contextmanager
    def format(self, kind: str, **details: str | None) -> Iterator[None]:
        if kind in self._open:  # such as bold text in a heading
            yield
            return
        start = len(self.text)
        self._open.add(kind)
        yield
        self._open.discard(kind)
        self._mark(kind, start, **details)

    @contextmanager
    def _indented(self, indent: str) -> Iterator[None]:
        outer, self._indent = self._indent, indent
        yield
        self._indent = outer

    def _mark(self, kind: str, start: int, **details: str | None) -> None:
        """Format everything written since ``start``."""
        ranges = [(start, len(self.text))]
        if kind not in _CODE + _QUOTES:
            # Telegram can't format code any further, so go around it.
            for code in [entity for entity in self.entities if entity.type in _CODE and entity.offset >= start]:
                begin, end = ranges.pop()
                ranges += [(begin, code.offset), (code.offset + code.length, end)]
        for begin, end in ranges:
            if kind not in _CODE:
                piece = self.text[begin:end]
                begin += len(piece) - len(piece.lstrip())
                end -= len(piece) - len(piece.rstrip())
            if end > begin:
                self.entities.append(MessageEntity(kind, begin, end - begin, **details))

    # ---------- Blocks ----------

    def blocks(self, nodes: list[SyntaxTreeNode]) -> None:
        previous = None
        for node in nodes:
            before = len(self.text)
            if previous is not None:
                self.newline(
                    blank=self._blank_before(node) and previous.type != "heading",
                    indent=node.type not in _FULL_WIDTH,
                )
            start = len(self.text)
            self._block(node)
            if len(self.text) == start:  # nothing to show, such as a comment
                self.text = self.text[:before]
            else:
                previous = node

    def _blank_before(self, node: SyntaxTreeNode) -> bool:
        """Whether the author left a blank line above this block."""
        return bool(node.map and node.map[0]) and not self._lines[node.map[0] - 1].strip(" \t>")

    def _block(self, node: SyntaxTreeNode) -> None:
        match node.type:
            case "heading":
                with self.format(MessageEntity.BOLD):
                    self.inline(node.children)
            case "bullet_list" | "ordered_list":
                self._list(node)
            case "blockquote":
                self._quote(node)
            case "fence" | "code_block":
                language = node.info.split()[0] if node.info.strip() else None
                with self.format(MessageEntity.PRE, language=language):
                    self.write(node.content.rstrip("\n"))
            case "table":
                self._table(node)
            case "hr":
                self.write("———")
            case "html_block":
                text = re.sub(r"<br\b[^>]*>", "\n", node.content, flags=re.IGNORECASE)
                text = _HTML.sub(lambda tag: "" if _is_html(tag) else tag[0], text)
                self.write("\n".join(line.strip() for line in text.splitlines() if line.strip()))
            case _:
                self.inline(node.children)

    def _list(self, node: SyntaxTreeNode) -> None:
        number = int(node.attrs.get("start", 1)) if node.type == "ordered_list" else None
        for index, item in enumerate(node.children):
            if index:
                self.newline(blank=self._blank_before(item))
            marker = _take_task_box(item) or ("•" if number is None else f"{number + index}.")
            self.write(f"{marker} ")
            if item.children and item.children[0].type in _FULL_WIDTH:
                self.newline(indent=False)
            with self._indented(f"{self._indent}   "):
                self.blocks(item.children)

    def _quote(self, node: SyntaxTreeNode) -> None:
        if MessageEntity.BLOCKQUOTE in self._open:  # Telegram has no quotes in quotes
            self.blocks(node.children)
            return
        start = len(self.text)
        self._open.add(MessageEntity.BLOCKQUOTE)
        with self._indented(""):
            self.blocks(node.children)
        self._open.discard(MessageEntity.BLOCKQUOTE)
        text = self.text[start:]
        is_long = text.count("\n") >= _QUOTE_LINES or len(text) > _QUOTE_CHARS
        self._mark(MessageEntity.EXPANDABLE_BLOCKQUOTE if is_long else MessageEntity.BLOCKQUOTE, start)

    def _table(self, node: SyntaxTreeNode) -> None:
        """Telegram has no tables: a narrow one is lined up as code, a wide one becomes a list."""
        rows = [row.children for section in node.children for row in section.children]
        texts = [[self._plain(cell) for cell in row] for row in rows]
        widths = [max(map(_width, column)) for column in zip(*texts)]
        if sum(widths) + 2 * (len(widths) - 1) <= _TABLE_WIDTH or len(rows) == 1:
            right = ["right" in str(cell.attrs.get("style", "")) for cell in rows[0]]
            lines = ["  ".join(_pad(*cell) for cell in zip(row, widths, right)).rstrip() for row in texts]
            lines.insert(1, "  ".join("─" * width for width in widths))
            with self.format(MessageEntity.PRE):
                self.write("\n".join(lines))
            return
        labels = texts[0]
        for index, row in enumerate(rows[1:], start=1):
            if index > 1:
                self.newline(blank=len(labels) > 2)
            self.write("• ")
            with self.format(MessageEntity.BOLD):
                self.inline(row[0].children)
            with self._indented(f"{self._indent}   "):
                for label, cell, text in list(zip(labels, row, texts[index]))[1:]:
                    if text:
                        self.newline()
                        self.write(f"{label}: " if label else "")
                        self.inline(cell.children)

    def _plain(self, node: SyntaxTreeNode) -> str:
        writer = _Writer(self._lines)
        writer.inline(node.children)
        return _from_units(writer.text).replace("\n", " ")

    # ---------- Text within a block ----------

    def inline(self, nodes: list[SyntaxTreeNode]) -> None:
        for node in nodes:
            match node.type:
                case "strong" | "em" | "s":
                    with self.format(_STYLES[node.type]):
                        self.inline(node.children)
                case "code_inline":
                    if MessageEntity.TEXT_LINK in self._open:  # a link can't hold code
                        self.write(node.content)
                    else:
                        with self.format(MessageEntity.CODE):
                            self.write(node.content)
                case "softbreak" | "hardbreak":
                    self.newline()
                case "link":
                    self._link(str(node.attrs.get("href", "")), node.children)
                case "image":
                    self.write("🖼 ")
                    self._link(str(node.attrs.get("src", "")), node.children, "image")
                case "html_inline":
                    self._html_tag(node.content)
                case _:
                    self.inline(node.children) if node.children else self.write(node.content)

    def _link(self, url: str, label: list[SyntaxTreeNode], default: str = "") -> None:
        start = len(self.text)
        if not _WEB_LINK.match(url):
            # A file in the workspace, say. Telegram can't open it, so name it.
            self.inline(label)
            if url and url.rsplit("/", 1)[-1] not in _from_units(self.text[start:]):
                self.write(f" ({url})" if len(self.text) > start else url)
            return
        with self.format(MessageEntity.TEXT_LINK, url=url):
            self.inline(label)
            if len(self.text) == start:
                self.write(default or url)

    def _html_tag(self, source: str) -> None:
        tag = _HTML.fullmatch(source)
        if not tag or not _is_html(tag):
            self.write(source)
            return
        name = (tag[2] or "").lower()
        if name == "br":
            self.newline()
        elif name in _HTML_STYLES and not tag[1]:
            self._html.append((name, len(self.text)))
        elif name in _HTML_STYLES:
            while self._html:
                opened, start = self._html.pop()
                if opened == name:
                    self._mark(_HTML_STYLES[name], start)
                    break


def _is_html(tag: re.Match) -> bool:
    return tag[2] is None or tag[2].lower() in _HTML_LAYOUT or tag[2].lower() in _HTML_STYLES


def _take_task_box(item: SyntaxTreeNode) -> str | None:
    """The tick box of a task list item, removed from its text."""
    first = item
    while first.children:
        first = first.children[0]
    box = _TASK_BOXES.get(first.content[:4]) if first.type == "text" and first.token else None
    if box:
        first.token.content = first.content[4:]
    return box


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else not unicodedata.combining(char) for char in text)


def _pad(text: str, width: int, right: bool) -> str:
    space = " " * (width - _width(text))
    return space + text if right else text + space


# ========== Long texts ==========

def _split(text: str, entities: list[MessageEntity]) -> Iterator[Message]:
    start = 0
    while start < len(text):
        end = _break_point(text, entities, start)
        piece = text[start:end].rstrip()
        if piece:
            yield Message(_from_units(piece), tuple(_clip(entities, start, start + len(piece))))
        in_code = any(e.type == MessageEntity.PRE and e.offset < end < e.offset + e.length for e in entities)
        start = end + len(text[end:]) - len(text[end:].lstrip("\n" if in_code else "\n "))


def _break_point(text: str, entities: list[MessageEntity], start: int) -> int:
    """Where a message starting at ``start`` should end."""
    limit = start + MessageLimit.MAX_TEXT_LENGTH
    # Telegram ignores the formatting beyond a maximum number of ranges.
    excess = [entity.offset for entity in entities if entity.offset + entity.length > start]
    if len(excess) > MessageLimit.MESSAGE_ENTITIES:
        limit = max(min(limit, excess[MessageLimit.MESSAGE_ENTITIES]), start + 1)
    if len(text) <= limit:
        return len(text)
    whole = [
        (entity.offset, entity.offset + entity.length) for entity in entities
        if entity.type == MessageEntity.PRE or entity.type in _QUOTES
    ]
    middle = (start + limit) // 2
    # Best between paragraphs, then between lines, if that leaves a well-filled message.
    places = [("\n\n", True, middle), ("\n", True, middle), ("\n", False, middle), (" ", False, middle)]
    if any(begin < limit < end and end - begin <= MessageLimit.MAX_TEXT_LENGTH for begin, end in whole):
        places.insert(2, ("\n", True, start))  # move code or a quote to the next message whole
    for separator, keep_whole, earliest in places:
        position = text.rfind(separator, earliest + 1, limit)
        while position > earliest:
            if not keep_whole or not any(begin < position < end for begin, end in whole):
                return position
            position = text.rfind(separator, earliest + 1, position)
    is_split_pair = "\ud800" <= text[limit - 1] <= "\udbff"
    return max(limit - is_split_pair, start + 1)


def _clip(entities: list[MessageEntity], start: int, end: int) -> Iterator[MessageEntity]:
    for entity in entities:
        begin, stop = max(entity.offset, start), min(entity.offset + entity.length, end)
        if stop > begin:
            yield MessageEntity(entity.type, begin - start, stop - begin, url=entity.url, language=entity.language)
