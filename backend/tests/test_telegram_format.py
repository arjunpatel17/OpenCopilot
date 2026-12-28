"""Markdown as it shows in Telegram: plain text plus the formatted ranges."""

import random
import unittest

from telegram.constants import MessageLimit

from app.services.telegram_format import code, escape, link, quote, render

RICH = """# Plan ✨
Three ideas: **Ram and Shabari’s Welcome** (free), *Dhruva*, and ~~none~~ `x_y`.

- **Costs for `generate_image`:** 2 credits 🎨
  1. nested [report](https://example.com/a_b?c=1)
  2. [book.json](/workspace/book.json)
- [x] done

| Step | Credits |
|---|---:|
| **Pictures** | 12 |

| Agent | Status | What it does |
|---|---|---|
| `story-designer` | New | Plans the story, the cast and every picture in it |

```python
def f(): return "**not bold**"
```

> Quoted **text**

Use `/agent <name>` or <name>.<br>End &amp; done
"""


def covered(message, entity) -> str:
    units = message.text.encode("utf-16-le")
    return units[2 * entity.offset:2 * (entity.offset + entity.length)].decode("utf-16-le")


def shown(markdown: str, **options) -> tuple[str, list[tuple[str, str]]]:
    message, = render(markdown, **options)
    return message.text, [(entity.type.value, covered(message, entity)) for entity in message.entities]


class FormatTests(unittest.TestCase):
    def test_markdown_becomes_telegram_formatting(self):
        for markdown, text, formats in (
            ("**Bold**, *italic*, ~~gone~~ and `code`", "Bold, italic, gone and code",
             [("bold", "Bold"), ("italic", "italic"), ("strikethrough", "gone"), ("code", "code")]),
            ("🎨🎨 **after emoji**", "🎨🎨 after emoji", [("bold", "after emoji")]),
            ("**bold with `code` in it**", "bold with code in it",
             [("bold", "bold with"), ("code", "code"), ("bold", "in it")]),
            ("## The **plan**\n\nText", "The plan\nText", [("bold", "The plan")]),
            ("Steps:\n- one\n  - *two*\n\n1. a\n2. b", "Steps:\n• one\n   • two\n\n1. a\n2. b", [("italic", "two")]),
            ("- [ ] open\n- [x] done", "☐ open\n☑ done", []),
            ("```python\nx = '**no**'\n```", "x = '**no**'", [("pre", "x = '**no**'")]),
            ("[site](https://a.b/c_d) and [plan.md](docs/plan.md) and [notes](docs/x.md)",
             "site and plan.md and notes (docs/x.md)", [("text_link", "site")]),
            ("> a **quote**\n> goes on", "a quote\ngoes on", [("blockquote", "a quote\ngoes on"), ("bold", "quote")]),
            ("one<br>two <b>three</b> &amp; <!-- hidden -->", "one\ntwo three &", [("bold", "three")]),
        ):
            with self.subTest(markdown=markdown):
                self.assertEqual(shown(markdown), (text, formats))

    def test_symbols_that_are_not_markdown_stay(self):
        for text in ("snake_case_name and 2 * 3 * 4", "/agent <name> <prompt> --email <addr>", "a ** b, $5 & 100%"):
            self.assertEqual(shown(text), (text, []))

    def test_a_long_quote_is_folded(self):
        self.assertEqual(shown(quote("\n".join("abcdefg")))[1], [("expandable_blockquote", "a\nb\nc\nd\ne\nf\ng")])

    def test_narrow_tables_are_lined_up_and_wide_ones_become_a_list(self):
        self.assertEqual(
            shown("| Step | Credits |\n|---|---:|\n| **Pictures** | 12 |\n| Voice | 5 |")[0],
            "Step      Credits\n────────  ───────\nPictures       12\nVoice           5",
        )
        text, formats = shown(
            "| Agent | Status | Does |\n|---|---|---|\n| [designer](https://a.b) | **New** | " + "plans " * 9 + "|"
        )
        self.assertTrue(text.startswith("• designer\n   Status: New\n   Does: plans plans"), text)
        self.assertIn(("text_link", "designer"), formats)

    def test_a_reply_being_written_does_not_flash_symbols(self):
        for markdown, text, formats in (
            ("Try **Ram and Sha", "Try Ram and Sha", [("bold", "Ram and Sha")]),
            ("Try **", "Try", []),
            ("Run `npm te", "Run npm te", [("code", "npm te")]),
            ("Run:\n```bash\nnpm te", "Run:\nnpm te", [("pre", "npm te")]),
        ):
            with self.subTest(markdown=markdown):
                self.assertEqual(shown(markdown, unfinished=True), (text, formats))

    def check(self, messages) -> None:
        for message in messages:
            length = len(message.text.encode("utf-16-le")) // 2
            self.assertTrue(0 < length <= MessageLimit.MAX_TEXT_LENGTH)
            self.assertLessEqual(len(message.entities), MessageLimit.MESSAGE_ENTITIES)
            open_until = []
            for entity in message.entities:
                begin, end = entity.offset, entity.offset + entity.length
                self.assertTrue(0 <= begin < end <= length)
                open_until = [other for other in open_until if other > begin]
                self.assertTrue(all(end <= other for other in open_until), "formats may nest, not overlap")
                open_until.append(end)

    def test_any_part_of_a_reply_is_valid(self):
        for end in range(1, len(RICH)):
            for unfinished in (True, False):
                self.check(render(RICH[:end], unfinished=unfinished))

    def test_long_replies_are_split_without_losing_text_or_formatting(self):
        listing = "```\n" + "\n".join(f"line {n}" for n in range(300)) + "\n```"
        messages = render(f"**Intro** {'word ' * 700}\n\n{listing}\n\n**End**")
        self.check(messages)
        self.assertEqual(len(messages), 2)
        self.assertEqual([entity.type for entity in messages[1].entities], ["pre", "bold"])

        messages = render("**Title**\n\n" + "\n".join(f"- item {n}" for n in range(500)))
        self.check(messages)
        self.assertEqual(len(messages), 2)  # not one for the title alone

        whole = "\n".join(f"a longer line {n}" for n in range(230))
        self.assertEqual([m.text for m in render(f"{'word ' * 100}\n\n```\n{whole}\n```")][1:], [whole])

        messages = render("```\n" + "\n".join(f"line {n}" for n in range(1500)) + "\n```")
        self.check(messages)
        self.assertEqual("\n".join(m.text for m in messages), "\n".join(f"line {n}" for n in range(1500)))
        self.assertTrue(all(m.entities[0].type == "pre" for m in messages))

        messages = render("\n".join(f"- [file {n}](https://a.b/{n})" for n in range(250)))
        self.check(messages)
        self.assertEqual(sum(len(m.entities) for m in messages), 250)
        self.check(render("🎨" * 5000))

    def test_plain_text_survives_escaping(self):
        rng = random.Random(7)
        for _ in range(500):
            text = "".join(rng.choice("ab 1.-+*_`~#>|=[]()<>!&\\\n") for _ in range(30))
            plain = "\n".join(line.strip() for line in text.splitlines() if line.strip())
            if plain:
                self.assertEqual(shown(escape(plain)), (plain, []))
        for text in ("a`b", "`a`", "x"):
            self.assertEqual(shown(code(text)), (text, [("code", text)]))
        self.assertEqual(shown(link("[x](y) *z*", "https://a.b/c%20d")), ("[x](y) *z*", [("text_link", "[x](y) *z*")]))


if __name__ == "__main__":
    unittest.main()
