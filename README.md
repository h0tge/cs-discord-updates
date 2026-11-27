# CS2 Update Notifier for Discord

Posts official Counter-Strike 2 updates to Discord channels through webhooks. It runs on GitHub Actions every 15 minutes, so there is nothing to host.

## What it posts

The previews below are generated from the bot's real payloads, for Valve's posts of November 2026. Discord's own rendering differs slightly in fonts and spacing.

### Patch notes

Each "Counter-Strike 2 Update" post becomes a Components V2 message. It has an orange container, and one block per Valve section (`[ MAPS ]`, `[ GAMEPLAY ]`, `[ MISC ]`…) with its own icon and real nested lists. A "Ver notas completas" button closes it. Long notes are split across several messages, so nothing is cut off.

<img src="docs/preview-patch.png" alt="Patch notes message: CS2 banner, title with date, MAPS and MISC sections with bullet lists, and a Ver notas completas button" width="560">

### News and blog posts

News gets a blue card instead. It shows the post's main image, a summary, up to four more images and a "Leer en Steam" button.

<img src="docs/preview-news.png" alt="News card: Cobblestone screenshot, post title with date, three paragraphs of summary, a 2x2 image gallery and a Leer en Steam button" width="560">

### Early update alert

The bot also watches CS2's public build id. When Valve ships a build before publishing the notes, the bot posts this alert straight away. When the notes arrive, the same message is edited into the notes. If no notes arrive within 12 hours, the alert is marked as an update without notes.

<img src="docs/preview-alert.png" alt="Yellow alert: CS2 se acaba de actualizar, build 26879581, notes not published yet" width="560">

If Discord rejects a Components V2 message, the bot sends the same content as a classic embed instead.

The bot never mentions a role or a user. Whoever wants to follow updates keeps the channel unmuted.

## Setup

1. **Create a webhook.** In Discord, open *Channel Settings → Integrations → Webhooks → New Webhook*, then copy its URL.
2. **Add repository secrets** in *Settings → Secrets and variables → Actions*:

   | Secret | Required | What it does |
   |---|---|---|
   | `DISCORD_WEBHOOK` | yes* | Webhook URL to post to |
   | `DISCORD_WEBHOOKS` | no | More webhook URLs, comma-separated (*one of the two is required) |

   Optionally, set the **repository variable** `BUILD_ALERTS` to `0` to turn off the early update alert.
3. **Allow the workflow to save its state.** In *Settings → Actions → General → Workflow permissions*, choose **Read and write permissions**.
4. **Try it.** In *Actions → Check CS2 Updates → Run workflow*, enter `0` in *send_entry* to post the newest feed entry without touching any state. Use `1`, `2`… for older entries, for example to see a news post.

## Running locally

```bash
pip install -r requirements-dev.txt
pytest -q                                          # tests, against a saved copy of the real feed
python cs2_notifier.py --send-entry 0 --dry-run    # print the Discord payload, send nothing
DISCORD_WEBHOOK=... python cs2_notifier.py --send-entry 0   # send to a test channel
```

`DRY_RUN=1` does the same as `--dry-run` for a normal run. Nothing is sent, and no state is written.

## Files

- `cs2_notifier.py`: the whole bot. It fetches the feed and the build id, converts Valve's HTML, builds the payloads, sends them, and saves the state.
- `last_update.txt`: link of the last feed entry posted. Written by the workflow.
- `state.json`: last known build id, the date of the last post, a pending update alert, and which webhooks already got a post when another one failed. Webhook URLs are stored only as a short hash, never in clear. Written by the workflow.
- `docs/`: the preview images used in this README.
- `tests/`: pytest suite, with a snapshot of the Steam feed in `tests/fixtures/`.
- `.github/workflows/main.yml`: the 15-minute schedule and the state commit.
- `.github/workflows/tests.yml`: runs the tests on every push.

## Behaviour worth knowing

- **First run:** only the newest entry is posted, not the whole feed. Set the repository variable `INITIAL_BACKFILL` to change how many, or to `0` to post nothing.
- **When a webhook fails:** the others are not posted to again. The failed one is retried on the next run.
- **Build ids** come from `api.steamcmd.net`, a third-party API. If it is down, the update alert is skipped, and patch notes still post as usual.

## License

[MIT](LICENSE). Not affiliated with Valve Corporation or Counter-Strike 2.
