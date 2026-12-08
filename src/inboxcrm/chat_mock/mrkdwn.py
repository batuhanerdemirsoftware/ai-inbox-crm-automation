"""Render the subset of Slack `mrkdwn` the cards use into safe HTML (escape first)."""

from __future__ import annotations

import html
import re

from markupsafe import Markup

_LINK = re.compile(r"&lt;(https?://[^|&\s]+)(?:\|([^&]+))?&gt;")
_MENTION = re.compile(r"&lt;@([A-Z0-9]+)&gt;")
_BOLD = re.compile(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])")
_ITALIC = re.compile(r"(?<![\w_])_([^_\n]+)_(?![\w_])")
_CODE = re.compile(r"`([^`\n]+)`")
_PRE = re.compile(r"```(.+?)```", re.S)


def render(text: str, users: dict[str, str] | None = None) -> Markup:
    """Mrkdwn -> HTML. Input is escaped before any markup is added (no HTML injection).

    Slack already sends `&lt;` for literal angle brackets, so entities are decoded once
    and everything is re-escaped here.
    """
    users = users or {}
    safe = html.escape(html.unescape(text), quote=True)
    blocks: list[str] = []

    def keep_pre(match: re.Match[str]) -> str:
        blocks.append(f"<pre>{match.group(1).strip()}</pre>")
        return f"\x00{len(blocks) - 1}\x00"

    safe = _PRE.sub(keep_pre, safe)
    lines: list[str] = []
    quote: list[str] = []
    for line in safe.split("\n"):
        if line.startswith("&gt;"):
            quote.append(line[4:].lstrip())
            continue
        if quote:
            lines.append("<blockquote>" + "<br>".join(quote) + "</blockquote>")
            quote = []
        lines.append(line)
    if quote:
        lines.append("<blockquote>" + "<br>".join(quote) + "</blockquote>")
    out = "<br>".join(lines).replace("</blockquote><br>", "</blockquote>")
    out = _LINK.sub(
        lambda m: (
            f'<a href="{m.group(1)}" rel="noopener noreferrer">{m.group(2) or m.group(1)}</a>'
        ),
        out,
    )
    out = _MENTION.sub(
        lambda m: f'<span class="mention">@{users.get(m.group(1), m.group(1))}</span>', out
    )
    out = _CODE.sub(r"<code>\1</code>", out)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _ITALIC.sub(r"<em>\1</em>", out)
    out = re.sub(r"\x00(\d+)\x00", lambda m: blocks[int(m.group(1))], out)
    return Markup(out)  # noqa: S704 - built only from escaped text and fixed tags
