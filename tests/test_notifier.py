"""Tests against a real snapshot of the Steam feed (tests/fixtures).

Run with: pytest -q
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import feedparser
import pytest

import cs2_notifier as n

FIXTURES = Path(__file__).parent / "fixtures"
FEED = feedparser.parse((FIXTURES / "steam_feed.xml").read_bytes())
ENTRIES = n.sorted_entries(FEED)  # oldest first
NEWEST = ENTRIES[-1]
HOOK_A = "https://discord.com/api/webhooks/1/aaa"
HOOK_B = "https://discord.com/api/webhooks/2/bbb"


def entry_titled(fragment: str):
    return next(e for e in ENTRIES if fragment in n.entry_html(e))


def all_li_texts(raw_html: str) -> list[str]:
    """Own text of every <li>, without its nested lists."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html, "html.parser")
    out = []
    for li in soup.find_all("li"):
        own = "".join(
            c.get_text(" ") if getattr(c, "name", None) not in ("ul", "ol") else ""
            for c in li.children
        )
        own = re.sub(r"\s+", " ", own).strip()
        if own:
            out.append(own)
    return out


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda e: n.get_entry_id(e)[-8:])
def test_every_list_item_appears_exactly_once(entry):
    post = n.parse_entry(entry)
    text = n._plain("\n".join(n.section_text(s) for s in post.sections))
    lines = [re.sub(r"^\s*(?:-|\d+\.)\s+", "", l).strip() for l in text.split("\n")]
    for li in all_li_texts(n.entry_html(entry)):
        assert lines.count(li) == 1, li


def test_nested_list_is_indented_not_merged():
    entry = entry_titled("Instance.Precache")
    body = "\n".join(s.body for s in n.parse_entry(entry).sections)
    assert "- Added Instance.Precache\n  - Returns a CSPrecache object" in body
    assert "PrecacheReturns" not in body


def test_news_summary_does_not_end_on_a_heading():
    news = next(e for e in ENTRIES if e.title == "The Cobbled Road to Singapore")
    summary = n.summarize(n.parse_entry(news))
    assert summary.endswith(" …")
    last = summary[: -len(" …")].split("\n")[-1]
    assert not last.startswith("#") and last.strip()


def test_section_markers_become_titles():
    post = n.parse_entry(NEWEST)
    assert [s.title for s in post.sections] == ["MAPS", "MISC"]
    assert post.is_patch
    first = n.section_text(post.sections[0])
    assert first.startswith("### 🗺️ MAPS\n**Cobblestone**\n- Fixed a spot")


def test_bb_h2_becomes_heading_and_news_gets_poster():
    entry = next(e for e in ENTRIES if e.title == "The Cobbled Road to Singapore")
    post = n.parse_entry(entry)
    assert post.kind == "news"
    body = "\n".join(s.body for s in post.sections)
    assert "### PGL Major Singapore 2026 Tournament Items" in body
    assert post.images[0].endswith("8e96d2f497ad35d8e7919ee24cfc3c97ebde0dff.png")  # the video poster


def test_markdown_is_escaped_but_links_survive():
    html = '<p>set sv_cheats 1 and see <a href="https://x.test/a_b">the *docs*</a></p><p>\\[ UI ]</p><ul><li>x</li></ul>'
    sections = n.build_sections(html)
    assert sections[0].body == r"set sv\_cheats 1 and see [the \*docs\*](https://x.test/a_b)"
    assert sections[1].title == "UI"


def test_bracketed_text_inside_a_sentence_is_not_a_section():
    sections = n.build_sections("<p>Fixed the [CS2] tag in the scoreboard</p>")
    assert sections[0].title is None
    assert "[CS2]" in sections[0].body


def test_entry_without_date_does_not_break_sorting():
    feed = feedparser.parse(
        b"<rss><channel><item><title>a</title><link>https://x/1</link></item>"
        b"<item><title>b</title><link>https://x/2</link><pubDate>Mon, 23 Nov 2026 23:02:07 +0000</pubDate></item>"
        b"</channel></rss>"
    )
    assert [e.title for e in n.sorted_entries(feed)] == ["a", "b"]


# --------------------------------------------------------------------------- #
# Rendering limits
# --------------------------------------------------------------------------- #


def _walk(components):
    for c in components:
        yield c
        yield from _walk(c.get("components", []))


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda e: n.get_entry_id(e)[-8:])
def test_v2_payloads_respect_discord_limits(entry):
    for payload in n.build_v2_messages(n.parse_entry(entry)):
        assert payload["flags"] == 1 << 15
        assert payload["allowed_mentions"] == {"parse": []}
        assert "content" not in payload and "embeds" not in payload
        assert n.v2_text_length(payload["components"]) <= n.V2_TEXT_LIMIT
        assert n.count_components(payload["components"]) <= n.V2_COMPONENT_LIMIT
        for c in _walk(payload["components"]):
            if c["type"] == n.C_BUTTON:
                assert c["style"] == n.BUTTON_LINK and c["url"].startswith("https://")
            if c["type"] == n.C_MEDIA_GALLERY:
                assert 1 <= len(c["items"]) <= n.MEDIA_GALLERY_MAX


def test_long_notes_split_into_several_messages_without_losing_text():
    items = "".join(f"<li>Change number {i} with a reasonably long description of what it does</li>" for i in range(300))
    html = f"<p>\\[ GAMEPLAY ]</p><ul>{items}</ul>"
    entry = feedparser.FeedParserDict(title="Counter-Strike 2 Update", link="https://x/9", summary=html)
    payloads = n.build_v2_messages(n.parse_entry(entry))
    assert len(payloads) > 1
    texts = "\n".join(c["content"] for p in payloads for c in _walk(p["components"]) if c["type"] == n.C_TEXT_DISPLAY)
    for i in range(300):
        assert f"Change number {i} " in texts
    # button only on the last message
    buttons = [[c for c in _walk(p["components"]) if c["type"] == n.C_BUTTON] for p in payloads]
    assert [len(b) for b in buttons] == [0] * (len(payloads) - 1) + [1]
    for p in payloads:
        assert n.v2_text_length(p["components"]) <= n.V2_TEXT_LIMIT


def test_embed_fallback_has_no_broken_timestamp_and_fits():
    for payload in n.build_embed_messages(n.parse_entry(NEWEST)):
        embed = payload["embeds"][0]
        assert len(embed["description"]) <= n.EMBED_DESCRIPTION_LIMIT
        assert "<t:" not in embed["footer"]["text"]
        assert "### " not in embed["description"]


def test_chunk_text_keeps_every_line():
    text = "\n".join(f"line {i} " + "x" * (i % 50) for i in range(500))
    chunks = n.chunk_text(text, 300)
    assert all(len(c) <= 300 for c in chunks)
    assert "\n".join(chunks).split("\n") == text.split("\n")


# --------------------------------------------------------------------------- #
# Run loop
# --------------------------------------------------------------------------- #


class FakeDiscord(n.Discord):
    def __init__(self, fail_hooks=(), reject_v2=False):
        super().__init__()
        self.calls = []
        self.fail_hooks = set(fail_hooks)
        self.reject_v2 = reject_v2
        self._next = 1000

    def _request(self, method, url, payload, params):
        self.calls.append({"method": method, "url": url, "payload": payload, "params": params})
        if any(url.startswith(h) for h in self.fail_hooks):
            raise n.DiscordError(500, "boom")
        if self.reject_v2 and payload.get("flags") == n.FLAG_IS_COMPONENTS_V2:
            raise n.DiscordError(400, "invalid form body")
        self._next += 1
        return {"id": str(self._next)}

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = {"feed": FEED, "build": "100"}
    monkeypatch.setattr(n, "fetch_feed", lambda *a, **k: state["feed"])
    monkeypatch.setattr(n, "fetch_buildid", lambda *a, **k: state["build"])
    monkeypatch.setattr(n.time, "sleep", lambda s: None)
    return state


def cfg(*hooks, **kw):
    return n.Config(webhooks=list(hooks) or [HOOK_A], **kw)


def write_cursor(entry):
    Path("last_update.txt").write_text(n.get_entry_id(entry), encoding="utf-8")


def test_first_run_sends_only_the_newest_entry(env):
    client = FakeDiscord()
    assert n.run(cfg(), client) == 0
    assert len(client.posts()) == 1
    assert Path("last_update.txt").read_text() == n.get_entry_id(NEWEST)
    state = json.loads(Path("state.json").read_text())
    assert state["buildid"] == "100" and state["pending_alert"] is None


def test_cursor_in_feed_sends_only_newer(env):
    write_cursor(ENTRIES[-3])
    client = FakeDiscord()
    n.run(cfg(), client)
    titles = [c["payload"]["components"][0]["components"][1]["content"] for c in client.posts()]
    assert len(titles) == 2
    assert Path("last_update.txt").read_text() == n.get_entry_id(NEWEST)


def test_v2_post_uses_query_params(env):
    write_cursor(ENTRIES[-2])
    client = FakeDiscord()
    n.run(cfg(), client)
    assert client.posts()[0]["params"] == {"wait": "true", "with_components": "true"}


def test_cursor_missing_from_feed_does_not_go_silent_or_flood(env):
    Path("last_update.txt").write_text("https://store.steampowered.com/news/app/730/view/gone", encoding="utf-8")
    client = FakeDiscord()
    n.run(cfg(), client)
    assert len(client.posts()) == 1  # newest only, not all 10 and not zero


def test_cursor_missing_uses_saved_date(env):
    Path("last_update.txt").write_text("https://store.steampowered.com/news/app/730/view/gone", encoding="utf-8")
    n.State(buildid="100", last_published=n.entry_timestamp(ENTRIES[-4])).save("state.json")
    client = FakeDiscord()
    n.run(cfg(), client)
    assert len(client.posts()) == 3


def test_failed_webhook_is_retried_alone(env):
    write_cursor(ENTRIES[-2])
    client = FakeDiscord(fail_hooks=[HOOK_B])
    n.run(cfg(HOOK_A, HOOK_B), client)
    assert Path("last_update.txt").read_text() == n.get_entry_id(ENTRIES[-2])  # cursor did not move
    state = json.loads(Path("state.json").read_text())
    assert state["partial"]["hooks"] == [n.hook_key(HOOK_A)]
    assert HOOK_A not in Path("state.json").read_text()  # webhook URLs never reach the repo

    client = FakeDiscord()
    n.run(cfg(HOOK_A, HOOK_B), client)
    assert [c["url"] for c in client.posts()] == [HOOK_B]
    assert Path("last_update.txt").read_text() == n.get_entry_id(NEWEST)
    assert json.loads(Path("state.json").read_text())["partial"] is None


def test_v2_rejected_falls_back_to_embed(env):
    write_cursor(ENTRIES[-2])
    client = FakeDiscord(reject_v2=True)
    n.run(cfg(), client)
    sent = [c for c in client.posts() if "embeds" in c["payload"]]
    assert len(sent) == 1
    assert sent[0]["params"] == {"wait": "true"}
    assert Path("last_update.txt").read_text() == n.get_entry_id(NEWEST)


def test_new_build_without_notes_alerts_then_edits_alert_into_notes(env):
    write_cursor(NEWEST)
    n.State(buildid="100").save("state.json")
    env["build"] = "101"
    feed_without_newest = feedparser.FeedParserDict(entries=ENTRIES[:-1])
    write_cursor(ENTRIES[-2])
    env["feed"] = feed_without_newest

    client = FakeDiscord()
    n.run(cfg(), client, now=2_000_000_000)
    assert len(client.posts()) == 1
    alert = client.posts()[0]["payload"]
    assert "se acaba de actualizar" in json.dumps(alert, ensure_ascii=False)
    pending = json.loads(Path("state.json").read_text())["pending_alert"]
    alert_id = pending["messages"][n.hook_key(HOOK_A)]["id"]

    env["feed"] = FEED  # Valve publishes the notes
    client = FakeDiscord()
    n.run(cfg(), client, now=2_000_000_600)
    patches = [c for c in client.calls if c["method"] == "PATCH"]
    assert len(patches) == 1 and not client.posts()
    assert patches[0]["url"] == f"{HOOK_A}/messages/{alert_id}"
    assert patches[0]["params"] == {"with_components": "true"}
    assert "MAPS" in json.dumps(patches[0]["payload"])
    assert json.loads(Path("state.json").read_text())["pending_alert"] is None


def test_new_build_and_notes_in_same_run_skip_alert(env):
    n.State(buildid="100").save("state.json")
    write_cursor(ENTRIES[-2])
    env["build"] = "101"
    client = FakeDiscord()
    n.run(cfg(), client)
    assert len(client.posts()) == 1
    assert "MAPS" in json.dumps(client.posts()[0]["payload"])


def test_news_post_does_not_resolve_pending_alert(env):
    news = next(e for e in ENTRIES if e.title == "The Cobbled Road to Singapore")
    idx = ENTRIES.index(news)
    write_cursor(ENTRIES[idx - 1])
    env["feed"] = feedparser.FeedParserDict(entries=ENTRIES[: idx + 1])
    pending = {"buildid": "101", "detected_at": 2_000_000_000, "messages": {n.hook_key(HOOK_A): {"id": "555", "v2": True}}}
    n.State(buildid="101", pending_alert=pending).save("state.json")
    client = FakeDiscord()
    n.run(cfg(), client, now=2_000_000_100)
    assert not [c for c in client.calls if c["method"] == "PATCH"]
    assert json.loads(Path("state.json").read_text())["pending_alert"] is not None


def test_alert_without_notes_expires(env):
    write_cursor(NEWEST)
    pending = {"buildid": "101", "detected_at": 1_000, "messages": {n.hook_key(HOOK_A): {"id": "555", "v2": True}}}
    n.State(buildid="101", pending_alert=pending).save("state.json")
    client = FakeDiscord()
    n.run(cfg(), client, now=1_000 + n.PENDING_ALERT_MAX_AGE + 1)
    patches = [c for c in client.calls if c["method"] == "PATCH"]
    assert len(patches) == 1 and "sin notas" in json.dumps(patches[0]["payload"], ensure_ascii=False)
    assert json.loads(Path("state.json").read_text())["pending_alert"] is None


def test_build_api_down_is_not_fatal(env):
    write_cursor(ENTRIES[-2])
    env["build"] = None
    client = FakeDiscord()
    assert n.run(cfg(), client) == 0
    assert len(client.posts()) == 1


def test_dry_run_writes_nothing(env, capsys):
    client = n.Discord(dry_run=True)
    n.run(cfg(dry_run=True), client)
    assert not Path("state.json").exists() and not Path("last_update.txt").exists()
    assert '"flags": 32768' in capsys.readouterr().out


def test_webhook_list_from_env():
    c = n.Config.from_env({"DISCORD_WEBHOOK": HOOK_A, "DISCORD_WEBHOOKS": f" {HOOK_B} ,{HOOK_A},"})
    assert c.webhooks == [HOOK_A, HOOK_B]


def test_build_change_right_after_a_patch_post_does_not_alert(env):
    write_cursor(ENTRIES[-2])
    n.State(buildid="100").save("state.json")
    client = FakeDiscord()
    n.run(cfg(), client, now=2_000_000_000)  # notes go out, build id not updated yet
    assert len(client.posts()) == 1
    env["build"] = "101"  # steamcmd catches up on the next run
    client = FakeDiscord()
    n.run(cfg(), client, now=2_000_000_900)
    assert not client.calls
    assert json.loads(Path("state.json").read_text())["pending_alert"] is None


def test_nothing_ever_mentions_anyone(env):
    """No role or user pings: people follow the channel or mute it."""
    n.State(buildid="100").save("state.json")
    write_cursor(ENTRIES[-3])
    env["build"] = "101"
    client = FakeDiscord()
    n.run(cfg(), client)
    pending = {"buildid": "1", "detected_at": 0, "messages": {n.hook_key(HOOK_A): {"id": "9", "v2": True}}}
    n.expire_alert(cfg(), client, n.State(pending_alert=pending), now=10**9)
    payloads = [c["payload"] for c in client.calls]
    payloads += [n.build_alert("1", 0, v2=v) for v in (True, False)]
    payloads += [p for e in ENTRIES for p in n.build_embed_messages(n.parse_entry(e))]
    assert len(payloads) > 3
    for p in payloads:
        assert p["allowed_mentions"] == {"parse": []}
        assert "<@" not in json.dumps(p)
