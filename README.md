# clipper

America First (Nick Fuentes) → vertical clips → Instagram Reels + X. Runs on this
Mac: ffmpeg + whisper.cpp (Metal) + an abliterated model for the editorial call.

## What is actually available (verified 2026-12-04)

- **Rumble is dead as a source**: `rumble.com/c/nickfuentes/rss` → HTTP 410.
- **He streams on Kick**: `kick.com/nickfuentes` (API: `/api/v2/channels/nickfuentes`,  
  live state + playback URL). Kick has no official RSS.
- **americafirst.plus is the archive**: the SSR catalog (1,757 `af` episodes, one
  HTML page = whole archive) carries `episode`, `airDate`, `duration`, `slug`.
  Each `/watch/<slug>` page mints signed CDN URLs: 1080p/720p/480p/360p HLS
  **plus an audio-only rendition** (~140 kbps).
- Range extraction from those playlists is cheap: 20 s of 1080p ≈ 3 s. There is
  no need to download a 2.5 h show to cut one clip.

`feed.py` therefore *is* the RSS feed: catalog + Kick live state → RSS 2.0 on
`127.0.0.1:8787/feed.xml`. Everything downstream reads the feed like any podcast.

## Pipeline

```
feed (catalog+kick) → discover → ingest (audio → whisper words) → select
   → render (HLS window → 1080x1920 + burned karaoke captions) → publish
```

- `asr.py` → `whisper-cli -ml 1 -sow`: one segment per word, absolute ms.
  ~13x realtime on M1 Pro (2.5 h show ≈ 11 min). Full-show audio is ~160 MB.
- `select_clips.py` → abliterated 24B (`thedrummer/cydonia-24b-v4.1`) in two
  passes: 8-min windows propose self-contained moments, then one ranking call
  writes title / IG caption / X caption / hashtags. No refusal layer, no
  sanitizing: the clip is him, the caption carries the framing.

## Clip grammar (what "good" means here)

No length target. The transcript is segmented into the subjects he actually
covers:

1. `segment()` sends 12-min windows of line-numbered transcript and asks only
   for the **line numbers where a new subject starts** (plus a label). Lines, not
   start/end times, so the model cannot fall back on a 60-second grid.
2. Blocks shorter than 45 s fold into the next one; boundaries snap to sentence
   starts/ends (`.?!` + capital, or a >=0.7 s pause + capital, so `the U.S.
   government?` is not cut at `U.S.`).
3. `score_blocks()` drops ads, greetings and superchat reading (score 0-2);
   `rank()` picks the posts and writes title/captions.
4. `trim_ads()` removes a promo that lands inside a picked block.

Sanity only: a block under 12 s or over 10 min is rejected (the latter is a bad
segmentation, not a clip). Everything else is whatever the content demands -
on ep 1788 that ranged from 55 s to 5.3 min with no padding or cutting to fit.

## Use

```bash
.venv/bin/python clip.py doctor                # add --json for [{id,status,detail,fix}]
.venv/bin/python clip.py feed --serve          # http://127.0.0.1:8787/feed.xml
.venv/bin/python clip.py discover
.venv/bin/python clip.py run --episode 1788    # ingest → select → render
.venv/bin/python clip.py publish --clip 1788:1234            # dry-run
.venv/bin/python clip.py publish --clip 1788:1234 --live
```

### Health check

`doctor` checks binaries, the whisper model, keys, and the two member secrets:
`~/.config/clipper/afp_rss_url` and `~/.config/clipper/afp_cookie` must be regular
0600 files; the feed must answer `HEAD` 200 with an `<enclosure>` in the body; a
members-only watch page must return a signed CDN manifest with the cookie (if it
does not, the line says "cookie expired or invalid"). Exit 0 unless a check is
`fail`; `warn` (e.g. no `IG_TOKEN`) does not fail. Only metadata is printed: status
codes, modes, byte counts, `has_token`.

### Backfill

`backfill` works through `new` episodes in the DB, ingest then select, one at a
time (the site rate-limits around 30 requests/minute). It is resumable: done
episodes are skipped, failures go back to `status='new'` with `error` set, and the
next run retries them.

```bash
.venv/bin/python clip.py backfill --dry-run --limit 5               # queue only, no network
.venv/bin/python clip.py backfill --from-ep 300 --to-ep 320 --limit 0 --yes
.venv/bin/python clip.py backfill --order newest --limit 3 --render 2
```

`--from-ep`/`--to-ep` are inclusive, `--limit` defaults to 1 (0 = all), `--order`
is `oldest` (default) or `newest`, `--interval` sleeps between episodes (4 s).
`audio.wav` is deleted after a successful select unless `--render N` renders the
top N picks. Three auth failures in a row (`401|403|paywall|sign in|expired`) stop
the run and print how to refresh the cookie. Without `--yes` it asks first.

State: `state.db` (SQLite). Media: `media/<episode>/<start>.mp4`. Working data:
`data/<episode>/` (audio.wav ~160 MB + words.json ~2 MB).

### Handing clips to Postline

`~/publisher` is a separate scheduler app (API on `127.0.0.1:8765`). This repo
only talks to its HTTP API; Postline knows nothing about where the files come
from.

```bash
POSTLINE_MOCK=1 make -C ~/publisher run                     # once, in another shell
.venv/bin/python export_postline.py --episode 1788 \
    --platforms instagram,x,tiktok --at 09:00 --tz America/New_York
.venv/bin/python export_postline.py --clips 1788:3592 --platforms instagram,x --dry-run
```

It uploads each rendered mp4 (Postline dedupes by SHA-256), names the asset from
the clip title, sends one target per platform with that platform's caption plus
hashtags, and prints which platforms refused the file and why (Facebook Reels cap
at 90 s; TikTok is private-only until the app is audited). Exported clip ids are
recorded in `data/postline_exported.json`; `--force` re-sends.

## Credentials (the only manual part)

| thing | env | notes |
|---|---|---|
| LLM | `OPENROUTER_API_KEY` or `api_key_file` | default file `~/openrouter/apikey.txt` |
| IG | `IG_TOKEN` | 60-day long-lived Instagram user token; `instagram_business_basic` + `instagram_business_content_publish`; professional account |
| IG media URL | `instagram.public_base` / `upload_cmd` | Meta cURLs the file: needs a public HTTPS URL, no auth |
| X | `X_USER_TOKEN`, `X_REFRESH_TOKEN`, `X_CLIENT_ID` | OAuth2 user token, scopes `tweet.write media.write offline.access`; 2 h life |

## Known limits

- IG: 3 s–15 min, ≤300 MB, H.264/AAC, moov front, closed GOP → encoder is set
  accordingly (`-g 60 -keyint_min 60 -sc_threshold 0 -flags +cgop`, 128 kbps audio).
- X: 0.5 s–20 min, ≤8 GB, H.264 High, ≤60 fps, 9:16 ok in theory; 720×1280 is
  the safe published size.
- Selection is only as good as the transcript; whisper mangles names. Prompt
  says "quote exactly" but captions are model-written, not transcript-derived.
- No face tracking, no b-roll, no music. Single-speaker desk shot only.
