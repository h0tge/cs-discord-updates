"""CS2 Update Notifier.

Watches the Counter-Strike 2 news feed on Steam and the public build id of
app 730, and posts to Discord through webhooks:

* patch notes, as a Components V2 message (one container per message, one
  block per ``[ SECTION ]``), split over several messages when they are long;
* news and blog posts, as a shorter card with the post's own images;
* an early "CS2 just updated" alert when a new build ships before Valve
  publishes the notes. The alert is edited into the notes once they arrive.

If Discord rejects a Components V2 message, the post is sent again as a
classic embed, so the worst case is the old behaviour, never silence.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import feedparser
import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("cs2_notifier")

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

APP_ID = "730"
FEED_URL = f"https://store.steampowered.com/feeds/news/app/{APP_ID}/"
BUILD_INFO_URL = f"https://api.steamcmd.net/v1/info/{APP_ID}"
HEADER_IMAGE_URL = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{APP_ID}/header.jpg"
USER_AGENT = "CS2-Update-Notifier/3.0 (+https://github.com/h0tge/cs-discord-updates)"

COLOR_PATCH = 0xDE9B35  # CS2 orange
COLOR_NEWS = 0x4B8FE2
COLOR_ALERT = 0xF0B232
COLOR_NO_NOTES = 0x80848E

# Discord limits. https://discord.com/developers/docs/components/reference
FLAG_IS_COMPONENTS_V2 = 1 << 15
V2_TEXT_LIMIT = 4000  # all Text Displays of one message together
V2_TEXT_BUDGET = 3800  # what we allow ourselves, with margin
V2_COMPONENT_LIMIT = 40  # nested components count
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_DESCRIPTION_BUDGET = 3900
SECTION_PIECE_BUDGET = 1800  # one Text Display, so a long section splits cleanly
NEWS_SUMMARY_CHARS = 900
MEDIA_GALLERY_MAX = 10

# Component types
C_ACTION_ROW = 1
C_BUTTON = 2
C_TEXT_DISPLAY = 10
C_MEDIA_GALLERY = 12
C_SEPARATOR = 14
C_CONTAINER = 17
BUTTON_LINK = 5

PATCH_TITLE_RE = re.compile(r"counter-strike 2 update|release notes", re.IGNORECASE)
SECTION_RE = re.compile(r"^\[\s*([A-Z0-9][A-Z0-9 &/'.\-_]*?)\s*\]$")

SECTION_EMOJI = {
    "MAPS": "🗺️",
    "MAP": "🗺️",
    "GAMEPLAY": "🎯",
    "WEAPONS": "🔫",
    "ITEMS": "🎁",
    "INVENTORY": "🎁",
    "MISC": "🧰",
    "MISCELLANEOUS": "🧰",
    "UI": "🖥️",
    "USER INTERFACE": "🖥️",
    "HUD": "🖥️",
    "AUDIO": "🔊",
    "SOUND": "🔊",
    "ANIMATION": "🏃",
    "ANIMATIONS": "🏃",
    "GRAPHICS": "🎨",
    "RENDERING": "🎨",
    "NETWORKING": "📡",
    "PREMIER": "🏆",
    "COMPETITIVE": "🏆",
    "MATCHMAKING": "🏆",
    "MAP SCRIPTING": "📜",
    "SCRIPTING": "📜",
    "WORKSHOP": "🛠️",
    "CS2 WORKSHOP": "🛠️",
    "SDK": "🛠️",
    "STEAM": "🎮",
    "ANTI-CHEAT": "🛡️",
}
DEFAULT_SECTION_EMOJI = "▸"

PENDING_ALERT_MAX_AGE = 12 * 3600  # give up waiting for notes after this
RECENT_PATCH_WINDOW = 3 * 3600  # a build change this soon after a patch post is that patch


# --------------------------------------------------------------------------- #
# Config and state
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    webhooks: list[str] = field(default_factory=list)
    feed_url: str = FEED_URL
    build_info_url: str = BUILD_INFO_URL
    last_update_file: str = "last_update.txt"
    state_file: str = "state.json"
    http_timeout: int = 15
    http_retries: int = 3
    initial_backfill: int = 1
    build_alerts: bool = True
    dry_run: bool = False

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None) -> "Config":
        env = dict(os.environ) if env is None else env
        webhooks: list[str] = []
        for raw in [env.get("DISCORD_WEBHOOK", "")] + env.get("DISCORD_WEBHOOKS", "").split(","):
            url = raw.strip()
            if url and url not in webhooks:
                webhooks.append(url)
        return cls(
            webhooks=webhooks,
            initial_backfill=_int(env.get("INITIAL_BACKFILL"), 1),
            build_alerts=env.get("BUILD_ALERTS", "1").strip().lower() not in ("0", "false", "no", ""),
            dry_run=env.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes"),
        )


def _int(value: Optional[str], default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


def hook_key(webhook_url: str) -> str:
    """Stable, non-secret name for a webhook. state.json is committed to a
    public repo, so the URL (which contains the token) must never go there."""
    return hashlib.sha256(webhook_url.encode("utf-8")).hexdigest()[:12]


@dataclass
class State:
    """Everything the notifier remembers between runs, besides the RSS cursor
    in last_update.txt (kept as-is so existing deployments keep working)."""

    buildid: Optional[str] = None
    last_published: Optional[int] = None
    last_patch_at: Optional[int] = None
    pending_alert: Optional[dict[str, Any]] = None
    partial: Optional[dict[str, Any]] = None

    @classmethod
    def load(cls, path: str) -> "State":
        if not os.path.exists(path):
            return cls()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning("state.json ilegible (%s); se empieza de cero", e)
            return cls()
        return cls(
            buildid=data.get("buildid"),
            last_published=data.get("last_published"),
            last_patch_at=data.get("last_patch_at"),
            pending_alert=data.get("pending_alert"),
            partial=data.get("partial"),
        )

    def save(self, path: str) -> None:
        data = {
            "buildid": self.buildid,
            "last_published": self.last_published,
            "last_patch_at": self.last_patch_at,
            "pending_alert": self.pending_alert,
            "partial": self.partial,
        }
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")


def get_last_id(filepath: str) -> Optional[str]:
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read().strip() or None
    return None


def save_last_id(filepath: str, entry_id: str) -> None:
    with open(filepath, "w", encoding="utf-8", newline="") as f:
        f.write(entry_id)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #


def _get(url: str, timeout: int, retries: int) -> Optional[requests.Response]:
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            logger.warning("Intento %d/%d fallido para %s: %s", attempt, retries, url, e)
        if attempt < retries:
            time.sleep(2**attempt)
    return None


def fetch_feed(url: str, timeout: int = 15, retries: int = 3) -> Optional[feedparser.FeedParserDict]:
    resp = _get(url, timeout, retries)
    if resp is None:
        return None
    feed = feedparser.parse(resp.content)
    if not feed.entries:
        logger.warning("Feed sin entradas: %s", url)
        return None
    return feed


def fetch_buildid(url: str, timeout: int = 15) -> Optional[str]:
    """Public-branch build id of CS2. Third-party API: any failure is logged
    and ignored, it must never block the RSS path."""
    resp = _get(url, timeout, retries=2)
    if resp is None:
        return None
    try:
        return str(resp.json()["data"][APP_ID]["depots"]["branches"]["public"]["buildid"])
    except (ValueError, KeyError, TypeError) as e:
        logger.warning("Respuesta inesperada de %s: %s", url, e)
        return None


# --------------------------------------------------------------------------- #
# HTML -> structured post
# --------------------------------------------------------------------------- #


@dataclass
class Block:
    kind: str  # "para" | "heading" | "list"
    markdown: str
    plain: str = ""


@dataclass
class Section:
    title: Optional[str]
    body: str


@dataclass
class Post:
    entry_id: str
    title: str
    link: str
    published: Optional[int]
    kind: str  # "patch" | "news"
    sections: list[Section]
    images: list[str]

    @property
    def is_patch(self) -> bool:
        return self.kind == "patch"


_MD_SPECIAL = re.compile(r"([\\*_~`|])")


def escape_md(text: str) -> str:
    return _MD_SPECIAL.sub(r"\\\1", text)


def _plain(markdown: str) -> str:
    return re.sub(r"\\([\\*_~`|])", r"\1", markdown).strip()


def _wrap(inner: str, marker: str) -> str:
    stripped = inner.strip()
    if not stripped:
        return inner
    lead = inner[: len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()) :]
    return f"{lead}{marker}{stripped}{marker}{trail}"


def _text_of(node: Tag) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ")).strip()


def _inline(node: Any) -> str:
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        text = str(node).replace(r"\[", "[").replace(r"\]", "]")
        return escape_md(re.sub(r"\s+", " ", text))
    if not isinstance(node, Tag):
        return ""
    name = node.name
    if name == "br":
        return "\n"
    if name in ("img", "video", "source", "script", "style", "iframe"):
        return ""
    inner = "".join(_inline(c) for c in node.children)
    if name in ("b", "strong"):
        return _wrap(inner, "**")
    if name in ("i", "em"):
        return _wrap(inner, "*")
    if name == "u":
        return _wrap(inner, "__")
    if name in ("s", "strike", "del"):
        return _wrap(inner, "~~")
    if name == "code":
        code = node.get_text().replace("`", "'")
        return f"`{code}`" if code.strip() else ""
    if name == "a":
        href = (node.get("href") or "").strip()
        text = inner.strip()
        if not href:
            return inner
        if not text or _text_of(node) == href:
            return href
        return f"[{text.replace('[', '(').replace(']', ')')}]({href})"
    return inner


def _list_lines(ul: Tag, depth: int) -> list[str]:
    """One line per <li>. The text of a nested list belongs to its own lines,
    never to the parent item's (that was the duplication bug)."""
    ordered = ul.name == "ol"
    lines: list[str] = []
    for n, li in enumerate(ul.find_all("li", recursive=False), 1):
        chunks: list[str] = []
        nested: list[str] = []
        for child in li.children:
            if isinstance(child, Tag) and child.name in ("ul", "ol"):
                nested.extend(_list_lines(child, depth + 1))
            elif isinstance(child, Tag) and child.name in ("p", "div"):
                chunks.append(f" {_inline(child)} ")
            else:
                chunks.append(_inline(child))
        text = re.sub(r"\s+", " ", "".join(chunks)).strip()
        if text:
            marker = f"{n}." if ordered else "-"
            lines.append(f"{'  ' * depth}{marker} {text}")
        lines.extend(nested)
    return lines


def _heading_level(tag: Tag) -> Optional[int]:
    if re.fullmatch(r"h[1-6]", tag.name or ""):
        return int(tag.name[1])
    for cls in tag.get("class") or []:
        m = re.fullmatch(r"bb_h([1-6])", cls)
        if m:
            return int(m.group(1))
    return None


_CONTAINER_TAGS = ("div", "section", "article", "span")
_BLOCK_CHILDREN = ["p", "ul", "ol", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"]


def _blocks(container: Tag) -> list[Block]:
    blocks: list[Block] = []
    buffer: list[str] = []

    def flush() -> None:
        text = "".join(buffer)
        buffer.clear()
        for para in re.split(r"\n\s*\n", text):
            para = "\n".join(line.strip() for line in para.strip().split("\n"))
            if para:
                blocks.append(Block("para", para, _plain(para)))

    for child in container.children:
        if not isinstance(child, Tag):
            buffer.append(_inline(child))
        elif child.name in ("ul", "ol"):
            flush()
            lines = _list_lines(child, 0)
            if lines:
                blocks.append(Block("list", "\n".join(lines)))
        elif _heading_level(child):
            flush()
            text = re.sub(r"\s+", " ", "".join(_inline(c) for c in child.children)).strip()
            if text:
                blocks.append(Block("heading", text, _text_of(child)))
        elif child.name == "p":
            flush()
            buffer.append(_inline(child))
            flush()
        elif child.name == "blockquote":
            flush()
            inner = "\n".join(b.markdown for b in _blocks(child))
            if inner.strip():
                blocks.append(Block("para", "\n".join(f"> {line}" for line in inner.split("\n"))))
        elif child.name in _CONTAINER_TAGS and child.find(_BLOCK_CHILDREN):
            flush()
            blocks.extend(_blocks(child))
        else:
            buffer.append(_inline(child))
    flush()
    return blocks


def extract_images(raw_html: str) -> list[str]:
    """Images in reading order: a video's poster counts at the video's
    position. Deduplicated."""
    soup = BeautifulSoup(raw_html, "html.parser")
    seen: list[str] = []
    for tag in soup.find_all(["video", "img"]):
        url = ((tag.get("poster") if tag.name == "video" else tag.get("src")) or "").strip()
        if url.startswith("http") and url not in seen:
            seen.append(url)
    return seen


def section_emoji(title: str) -> str:
    return SECTION_EMOJI.get(title.upper().strip(), DEFAULT_SECTION_EMOJI)


def build_sections(raw_html: str) -> list[Section]:
    """Split a post into sections at Valve's ``[ SECTION ]`` markers. A short
    line right before a list (a map name, say) becomes its bold label."""
    blocks = _blocks(BeautifulSoup(raw_html, "html.parser"))

    sections: list[Section] = []
    title: Optional[str] = None
    parts: list[str] = []

    def close() -> None:
        body = "\n\n".join(parts).strip()
        if body or title:
            sections.append(Section(title, body))

    last_was_label = False
    for i, block in enumerate(blocks):
        m = SECTION_RE.match(block.plain) if block.kind == "para" else None
        if m:
            close()
            title, parts, last_was_label = m.group(1).strip(), [], False
            continue
        if block.kind == "heading":
            parts.append(f"### {block.markdown}")
            last_was_label = False
            continue
        if block.kind == "list" and last_was_label:
            parts[-1] = f"{parts[-1]}\n{block.markdown}"
            last_was_label = False
            continue
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        is_label = (
            block.kind == "para"
            and nxt is not None
            and nxt.kind == "list"
            and len(block.plain) <= 60
            and "\n" not in block.markdown
            and not block.plain.endswith((".", "!", "?", ":"))
        )
        parts.append(f"**{block.markdown}**" if is_label else block.markdown)
        last_was_label = is_label
    close()
    return sections


def get_entry_id(entry: Any) -> str:
    link = (entry.get("link") or "").strip()
    return re.sub(r"\?.*$", "", link)


def entry_timestamp(entry: Any) -> Optional[int]:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    try:
        return calendar.timegm(parsed)
    except (TypeError, ValueError, OverflowError):
        return None


def entry_html(entry: Any) -> str:
    content = entry.get("content")
    if content:
        return content[0].get("value", "")
    return entry.get("summary") or entry.get("description") or ""


def parse_entry(entry: Any) -> Post:
    raw = entry_html(entry)
    images = extract_images(raw)
    for enc in entry.get("enclosures") or []:
        href = enc.get("href") or ""
        if href.startswith("http") and (enc.get("type") or "image").startswith("image") and href not in images:
            images.append(href)
    title = (entry.get("title") or "Counter-Strike 2").strip()
    return Post(
        entry_id=get_entry_id(entry),
        title=title,
        link=(entry.get("link") or "").strip(),
        published=entry_timestamp(entry),
        kind="patch" if PATCH_TITLE_RE.search(title) else "news",
        sections=build_sections(raw),
        images=images,
    )


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def chunk_text(text: str, limit: int) -> list[str]:
    """Split on line boundaries. A line longer than the limit is split on
    spaces. Never cuts inside a line that fits."""
    pieces: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            head, line = line[:cut], line[cut:].lstrip()
            if current:
                pieces.append(current)
                current = ""
            pieces.append(head)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        pieces.append(current)
    return [p.strip("\n") for p in pieces if p.strip()]


def section_text(section: Section, continued: bool = False) -> str:
    if not section.title:
        return section.body
    label = f"### {section_emoji(section.title)} {escape_md(section.title)}"
    if continued:
        label += " *(cont.)*"
    return f"{label}\n{section.body}".strip()


def section_pieces(sections: Iterable[Section]) -> list[str]:
    pieces: list[str] = []
    for section in sections:
        bodies = chunk_text(section.body, SECTION_PIECE_BUDGET - 60) if section.body else [""]
        for n, body in enumerate(bodies):
            pieces.append(section_text(Section(section.title, body), continued=n > 0))
    return [p for p in pieces if p.strip()]


def summarize(post: Post, limit: int = NEWS_SUMMARY_CHARS) -> str:
    text = "\n\n".join(section_text(s) for s in post.sections).strip()
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = text.rfind(" ", 0, limit)
    lines = text[: max(cut, 1)].rstrip().split("\n")
    # A heading or bold label whose content was cut off would dangle at the end.
    while len(lines) > 1 and (not lines[-1].strip() or lines[-1].startswith("#") or re.fullmatch(r"\*\*.*\*\*", lines[-1])):
        lines.pop()
    return "\n".join(lines).rstrip() + " …"


def time_line(ts: Optional[int]) -> str:
    return f"-# <t:{ts}:D> · <t:{ts}:R>" if ts else ""


def _text(content: str) -> dict:
    return {"type": C_TEXT_DISPLAY, "content": content}


def _separator(divider: bool = True) -> dict:
    return {"type": C_SEPARATOR, "divider": divider, "spacing": 1}


def _gallery(urls: list[str]) -> dict:
    return {"type": C_MEDIA_GALLERY, "items": [{"media": {"url": u}} for u in urls[:MEDIA_GALLERY_MAX]]}


def _link_row(buttons: list[tuple[str, str]]) -> dict:
    return {
        "type": C_ACTION_ROW,
        "components": [{"type": C_BUTTON, "style": BUTTON_LINK, "label": label, "url": url} for label, url in buttons],
    }


def _container(color: int, components: list[dict]) -> dict:
    return {"type": C_CONTAINER, "accent_color": color, "components": components}


NO_MENTIONS = {"parse": []}  # the bot never pings anyone


def _v2_message(components: list[dict]) -> dict:
    return {"flags": FLAG_IS_COMPONENTS_V2, "components": components, "allowed_mentions": NO_MENTIONS}


def count_components(components: list[dict]) -> int:
    return sum(1 + count_components(c.get("components", [])) for c in components)


def v2_text_length(components: list[dict]) -> int:
    total = 0
    for c in components:
        if c.get("type") == C_TEXT_DISPLAY:
            total += len(c["content"])
        total += v2_text_length(c.get("components", []))
    return total


def build_v2_messages(post: Post) -> list[dict]:
    """Components V2 payloads for a post. Patch notes may span several
    messages; news is always one card with a summary."""
    emoji = "🛠️" if post.is_patch else "📰"
    header = f"## {emoji} {escape_md(post.title)}"
    when = time_line(post.published)
    if when:
        header += f"\n{when}"
    button = _link_row([("Ver notas completas" if post.is_patch else "Leer en Steam", post.link)])
    color = COLOR_PATCH if post.is_patch else COLOR_NEWS

    if not post.is_patch:
        inner: list[dict] = []
        if post.images:
            inner.append(_gallery(post.images[:1]))
        inner.append(_text(header))
        summary = summarize(post)
        if summary:
            inner.append(_text(summary))
        extra = post.images[1:5]
        if extra:
            inner.append(_gallery(extra))
        inner.append(button)
        return [_v2_message([_container(color, inner)])]

    pieces = section_pieces(post.sections) or ["*Esta entrada no trae texto. Abre las notas completas.*"]
    banner = post.images[0] if post.images else HEADER_IMAGE_URL

    groups: list[list[dict]] = []
    current: list[dict] = [_gallery([banner]), _text(header)]
    used_text = len(header)
    # container + children so far + the button row added at the end (row + 1 button)
    used_components = 1 + count_components(current) + 2

    for piece in pieces:
        if used_text + len(piece) > V2_TEXT_BUDGET or used_components + 2 > V2_COMPONENT_LIMIT:
            groups.append(current)
            current = []
            used_text = 120  # room for the "continuación" line
            used_components = 1 + 1 + 2
        current.append(_separator())
        current.append(_text(piece))
        used_text += len(piece)
        used_components += 2
    groups.append(current)

    payloads: list[dict] = []
    total = len(groups)
    for n, inner in enumerate(groups, 1):
        if n > 1:
            inner = [_text(f"-# {escape_md(post.title)} · continuación {n}/{total}")] + inner
        if n == total:
            inner = inner + [button]
        payloads.append(_v2_message([_container(color, inner)]))
    return payloads


def _embed_markdown(text: str) -> str:
    """Downgrade '#' headings and '-#' subtext to bold and plain lines for
    embeds, which are only a fallback."""
    out = []
    for line in text.split("\n"):
        if line.startswith("-# "):
            out.append(line[3:])
        elif re.match(r"#{1,3} ", line):
            out.append(f"**{line.lstrip('#').strip()}**")
        else:
            out.append(line)
    return "\n".join(out)


def build_embed_messages(post: Post) -> list[dict]:
    """Classic embed payloads, used only when Discord rejects V2."""
    color = COLOR_PATCH if post.is_patch else COLOR_NEWS
    body = "\n\n".join(section_text(s) for s in post.sections) if post.is_patch else summarize(post)
    chunks = chunk_text(_embed_markdown(body), EMBED_DESCRIPTION_BUDGET) or [""]
    payloads = []
    for n, chunk in enumerate(chunks, 1):
        embed: dict[str, Any] = {
            "title": post.title if n == 1 else f"{post.title} ({n}/{len(chunks)})",
            "url": post.link,
            "description": chunk,
            "color": color,
            "footer": {"text": "Steam News · Counter-Strike 2"},
        }
        if n == 1 and post.images:
            embed["thumbnail" if post.is_patch else "image"] = {"url": post.images[0]}
        if post.published:
            embed["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(post.published))
        payloads.append({"embeds": [embed], "allowed_mentions": NO_MENTIONS})
    return payloads


ALERT_TITLE = "⚠️ CS2 se acaba de actualizar"
ALERT_BODY = "Valve todavía no ha publicado las notas. Este mensaje se actualizará solo cuando salgan."


def build_alert(buildid: str, detected_at: int, v2: bool) -> dict:
    line = f"Build `{buildid}` · <t:{detected_at}:R>"
    if v2:
        return _v2_message([_container(COLOR_ALERT, [_text(f"### {ALERT_TITLE}\n{line}\n{ALERT_BODY}")])])
    return {
        "embeds": [{"title": ALERT_TITLE, "description": f"{line}\n{ALERT_BODY}", "color": COLOR_ALERT}],
        "allowed_mentions": NO_MENTIONS,
    }


def build_no_notes(buildid: str, detected_at: int, v2: bool) -> dict:
    title = "ℹ️ Actualización de CS2 sin notas"
    text = f"Build `{buildid}` · <t:{detected_at}:R>\nValve no ha publicado notas para esta actualización."
    if v2:
        return _v2_message([_container(COLOR_NO_NOTES, [_text(f"### {title}\n{text}")])])
    return {"content": "", "embeds": [{"title": title, "description": text, "color": COLOR_NO_NOTES}], "allowed_mentions": NO_MENTIONS}


def build_notes_below(v2: bool) -> dict:
    """Replaces an alert that cannot become the notes itself (it was sent in
    the other format, and a message cannot switch between embed and V2)."""
    title = "✅ Notas publicadas"
    text = "Las notas de esta actualización están en el mensaje siguiente."
    if v2:
        return _v2_message([_container(COLOR_PATCH, [_text(f"### {title}\n{text}")])])
    return {"content": "", "embeds": [{"title": title, "description": text, "color": COLOR_PATCH}], "allowed_mentions": NO_MENTIONS}


# --------------------------------------------------------------------------- #
# Discord client
# --------------------------------------------------------------------------- #


class DiscordError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status


class Discord:
    def __init__(self, timeout: int = 15, dry_run: bool = False, session: Optional[requests.Session] = None):
        self.timeout = timeout
        self.dry_run = dry_run
        self.session = session or requests.Session()
        self._dry_counter = 0

    def _request(self, method: str, url: str, payload: dict, params: dict) -> dict:
        if self.dry_run:
            self._dry_counter += 1
            print(json.dumps({"method": method, "params": params, "payload": payload}, ensure_ascii=False, indent=2))
            return {"id": f"dry-run-{self._dry_counter}"}
        for attempt in range(1, 4):
            try:
                resp = self.session.request(method, url, json=payload, params=params, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == 3:
                    raise DiscordError(0, str(e)) from e
                time.sleep(2**attempt)
                continue
            if resp.status_code == 429:
                try:
                    wait = float(resp.json().get("retry_after", 1))
                except ValueError:
                    wait = 1.0
                logger.warning("Rate limit de Discord; esperando %.1f s", wait)
                time.sleep(min(wait, 30) + 0.25)
                continue
            if resp.status_code >= 500 and attempt < 3:
                time.sleep(2**attempt)
                continue
            if resp.status_code >= 400:
                raise DiscordError(resp.status_code, resp.text)
            return resp.json() if resp.content else {}
        raise DiscordError(429, "rate limited")

    def post(self, webhook: str, payload: dict, v2: bool) -> str:
        params = {"wait": "true"}
        if v2:
            params["with_components"] = "true"
        return str(self._request("POST", webhook, payload, params).get("id", ""))

    def edit(self, webhook: str, message_id: str, payload: dict, v2: bool) -> None:
        base, _, query = webhook.partition("?")
        url = f"{base.rstrip('/')}/messages/{message_id}" + (f"?{query}" if query else "")
        self._request("PATCH", url, payload, {"with_components": "true"} if v2 else {})


def send_post(client: Discord, webhook: str, post: Post, edit: Optional[dict] = None) -> None:
    """Send a post to one webhook. With ``edit`` ({"id", "v2"}), the first
    message replaces that pending alert instead of being posted.

    Raises DiscordError if nothing could be delivered."""
    try:
        _send_payloads(client, webhook, build_v2_messages(post), True, edit)
        return
    except DiscordError as e:
        if e.status != 400:
            raise
        logger.warning("Discord rechazó Components V2 (%s); se envía como embed", e)
    _send_payloads(client, webhook, build_embed_messages(post), False, edit)


def _send_payloads(client: Discord, webhook: str, payloads: list[dict], v2: bool, edit: Optional[dict]) -> None:
    rest = payloads
    if edit and bool(edit.get("v2")) == v2:
        try:
            client.edit(webhook, edit["id"], payloads[0], v2)
            rest = payloads[1:]
        except DiscordError as e:
            if e.status == 400:
                raise
            logger.warning("No se pudo editar el aviso %s (%s); se publica nuevo", edit["id"], e)
    elif edit:
        try:
            client.edit(webhook, edit["id"], build_notes_below(bool(edit.get("v2"))), bool(edit.get("v2")))
        except DiscordError as e:
            logger.warning("No se pudo actualizar el aviso %s: %s", edit["id"], e)
    for payload in rest:
        client.post(webhook, payload, v2)


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #


def sorted_entries(feed: Optional[feedparser.FeedParserDict]) -> list[Any]:
    if not feed:
        return []
    return sorted(feed.entries, key=lambda e: entry_timestamp(e) or 0)


def select_new(entries: list[Any], cursor: Optional[str], last_published: Optional[int], backfill: int) -> list[Any]:
    if not entries:
        return []
    if cursor is None:
        return entries[-backfill:] if backfill > 0 else []
    ids = [get_entry_id(e) for e in entries]
    if cursor in ids:
        return entries[ids.index(cursor) + 1 :]
    if last_published:
        logger.warning("El último ID ya no está en el feed; se usa la fecha guardada")
        return [e for e in entries if (entry_timestamp(e) or 0) > last_published]
    logger.warning("El último ID ya no está en el feed y no hay fecha guardada; solo se envía la entrada más reciente")
    return entries[-1:]


def maybe_alert(cfg: Config, client: Discord, state: State, buildid: Optional[str], new_posts: list[Post], now: int) -> None:
    if not buildid:
        return
    previous = state.buildid
    state.buildid = buildid
    if previous is None:
        logger.info("Build actual registrada sin avisar: %s", buildid)
        return
    if buildid == previous:
        return
    logger.info("Build nueva: %s → %s", previous, buildid)
    if any(p.is_patch for p in new_posts):
        logger.info("Las notas salen en esta misma ejecución; no hace falta aviso")
        return
    if state.last_patch_at and now - state.last_patch_at < RECENT_PATCH_WINDOW:
        logger.info("Ya se publicaron notas hace poco; la build nueva es ese parche")
        return
    if state.pending_alert:
        state.pending_alert["buildid"] = buildid
        return
    messages: dict[str, dict] = {}
    for webhook in cfg.webhooks:
        try:
            try:
                mid = client.post(webhook, build_alert(buildid, now, v2=True), True)
                messages[hook_key(webhook)] = {"id": mid, "v2": True}
            except DiscordError as e:
                if e.status != 400:
                    raise
                mid = client.post(webhook, build_alert(buildid, now, v2=False), False)
                messages[hook_key(webhook)] = {"id": mid, "v2": False}
        except DiscordError as e:
            logger.error("No se pudo enviar el aviso de build a %s: %s", hook_key(webhook), e)
    if messages:
        state.pending_alert = {"buildid": buildid, "detected_at": now, "messages": messages}


def expire_alert(cfg: Config, client: Discord, state: State, now: int) -> None:
    pending = state.pending_alert
    if not pending or now - int(pending.get("detected_at", now)) < PENDING_ALERT_MAX_AGE:
        return
    by_key = {hook_key(w): w for w in cfg.webhooks}
    for key, msg in (pending.get("messages") or {}).items():
        webhook = by_key.get(key)
        if not webhook:
            continue
        try:
            payload = build_no_notes(pending["buildid"], int(pending["detected_at"]), bool(msg.get("v2")))
            client.edit(webhook, msg["id"], payload, bool(msg.get("v2")))
        except DiscordError as e:
            logger.warning("No se pudo cerrar el aviso %s: %s", msg.get("id"), e)
    logger.info("Aviso de build %s cerrado: no llegaron notas en %d h", pending["buildid"], PENDING_ALERT_MAX_AGE // 3600)
    state.pending_alert = None


def deliver(cfg: Config, client: Discord, state: State, post: Post) -> bool:
    """Send one post to every webhook that has not received it yet. If one
    fails, remember which ones did, so the next run does not repeat them."""
    done = set(state.partial["hooks"]) if state.partial and state.partial.get("entry") == post.entry_id else set()
    pending = state.pending_alert if post.is_patch else None
    alert_msgs = (pending or {}).get("messages") or {}
    ok = True
    for webhook in cfg.webhooks:
        key = hook_key(webhook)
        if key in done:
            continue
        try:
            send_post(client, webhook, post, edit=alert_msgs.get(key))
            done.add(key)
            logger.info("Enviado a %s: %s", key, post.title)
        except DiscordError as e:
            ok = False
            logger.error("Error enviando «%s» a %s: %s", post.title, key, e)
    if ok:
        state.partial = None
        if pending:
            state.pending_alert = None
    else:
        state.partial = {"entry": post.entry_id, "hooks": sorted(done)}
    return ok


def run(cfg: Config, client: Discord, now: Optional[int] = None) -> int:
    now = int(time.time()) if now is None else now
    if not cfg.webhooks:
        logger.error("Falta DISCORD_WEBHOOK o DISCORD_WEBHOOKS")
        return 1

    state = State.load(cfg.state_file)
    cursor = get_last_id(cfg.last_update_file)

    feed = fetch_feed(cfg.feed_url, cfg.http_timeout, cfg.http_retries)
    if feed is None:
        logger.error("No se pudo leer el feed de Steam")
    entries = sorted_entries(feed)

    new_entries = select_new(entries, cursor, state.last_published, cfg.initial_backfill)
    if cursor is None and entries and not new_entries and not cfg.dry_run:
        save_last_id(cfg.last_update_file, get_entry_id(entries[-1]))
    new_posts = [parse_entry(e) for e in new_entries]
    logger.info("%d entrada(s) nueva(s)", len(new_posts))

    buildid = fetch_buildid(cfg.build_info_url, cfg.http_timeout) if cfg.build_alerts else None
    maybe_alert(cfg, client, state, buildid, new_posts, now)

    for post in new_posts:
        if not deliver(cfg, client, state, post):
            break
        if not cfg.dry_run:
            save_last_id(cfg.last_update_file, post.entry_id)
        if post.published:
            state.last_published = max(state.last_published or 0, post.published)
        if post.is_patch:
            state.last_patch_at = now

    expire_alert(cfg, client, state, now)

    if not cfg.dry_run:
        state.save(cfg.state_file)
    return 0


def send_entry(cfg: Config, client: Discord, index: int) -> int:
    """Send one feed entry (0 = newest) to every webhook without touching
    state. For checking the format from the Actions tab."""
    entries = sorted_entries(fetch_feed(cfg.feed_url, cfg.http_timeout, cfg.http_retries))
    if not entries:
        logger.error("No se pudo leer el feed de Steam")
        return 1
    newest_first = list(reversed(entries))
    if not 0 <= index < len(newest_first):
        logger.error("Índice fuera de rango: el feed tiene %d entradas", len(newest_first))
        return 1
    post = parse_entry(newest_first[index])
    webhooks = cfg.webhooks or (["https://discord.invalid/dry-run"] if cfg.dry_run else [])
    if not webhooks:
        logger.error("Falta DISCORD_WEBHOOK o DISCORD_WEBHOOKS")
        return 1
    failed = False
    for webhook in webhooks:
        try:
            send_post(client, webhook, post)
        except DiscordError as e:
            failed = True
            logger.error("Error enviando a %s: %s", hook_key(webhook), e)
    return 1 if failed else 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CS2 Update Notifier for Discord")
    parser.add_argument("--dry-run", action="store_true", help="print payloads instead of sending; state is not written")
    parser.add_argument("--send-entry", type=int, metavar="N", help="send feed entry N (0 = newest) and exit, without touching state")
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    cfg.dry_run = cfg.dry_run or args.dry_run
    client = Discord(timeout=cfg.http_timeout, dry_run=cfg.dry_run)
    if args.send_entry is not None:
        return send_entry(cfg, client, args.send_entry)
    return run(cfg, client)


if __name__ == "__main__":
    sys.exit(main())
