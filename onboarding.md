# Onboarding: clipper

Agent-facing guide to a CLI pipeline that turns a livestream archive into vertical,
captioned clips and publishes them to Instagram Reels and X.

Read `README.md` for the design rationale and the verified facts about the sources.
This file is the operational map: what to set up, what to run, what not to break.

## What it does

```
feed / catalog → discover → ingest (audio → whisper words) → select (LLM picks moments,
title + captions) → render (HLS window → 1080x1920 mp4 + cover + 720x1280 copy) → publish
```

No length target: `select` segments the transcript by topic, scores each block for
standalone value, and renders the top picks per episode. Sanity limits only
(12 s min, 10 min max). Boundaries are snapped to sentence starts/ends.

## Layout

| path | role |
|---|---|
| `clip.py` | CLI entry point; all stages + `doctor`, `feed`, `backfill`, `run` |
| `afplus.py` | source access: catalog, signed HLS URLs, RSS audio, page probes |
| `feed.py` | serves the catalog as RSS on `127.0.0.1:8787/feed.xml` |
| `asr.py` | whisper.cpp wrapper; word-level JSON (`words.json`) |
| `select_clips.py` | LLM segmentation, scoring, ranking, titles/captions |
| `captions.py` | Pillow karaoke caption rasterizer (no libass needed) |
| `render.py` | ffmpeg render: HLS range grab, 9:16 canvas, captions, loudnorm |
| `publish.py` | Instagram Graph and X API v2 uploads |
| `export_postline.py` | optional: hand rendered clips to an external scheduler API |
| `store.py` | SQLite (`state.db`): `episodes`, `clips`, `posts` |
| `config.toml` | all settings; no secret values in it |
| `tests/` | network-free pytest suite |
| `deploy/com.clipper.plist` | launchd template; edit paths, then copy to `~/Library/LaunchAgents/` |
| `logs/` | created on demand; runtime logs (`logs/run.log`) go here when started by the launchd template |

Paths created at runtime (all gitignored): `state.db`, `data/<episode>/` (`audio.wav`,
`words.json`, `urls.json`), `media/<episode>/<start>.mp4|.jpg|.x.mp4`, `models/`,
`.venv/`.

## What it needs

| to produce an `.mp4` | what it is | how to install |
|---|---|---|
| `ffmpeg` + `ffprobe` | source range grab, 9:16 compose, karaoke burn-in, loudnorm, encode | `brew install ffmpeg` (macOS); `apt install ffmpeg` (Linux) |
| `whisper-cli` + model | word-level transcript (`words.json`) used by select and caption timing | `brew install whisper.cpp`; model: see below (~1.6 GB) |
| `Pillow` | caption rasterizer; only Python runtime dependency | `pip install Pillow` (in the venv) |
| Fonts | Arial Black / Impact / Arial Bold at `/System/Library/Fonts/Supplemental/` | present on macOS; elsewhere edit `FONT_CANDIDATES` in `captions.py` |
| Archive session + RSS | episode metadata, signed HLS video, feed audio | your `afp_cookie` and `afp_rss_url` files (Configure step 1) |

Required only for **select** (the step that chooses moments and writes titles/captions):
an OpenAI-compatible LLM key — default `OPENROUTER_API_KEY`, model
`thedrummer/cydonia-24b-v4.1` (any chat model can be substituted in `[llm]`).
`render` itself is fully local and calls no model.

Required only for **publish** (you can render and keep `.mp4`s without these):
Instagram (`IG_TOKEN`, plus `instagram.public_base` or `instagram.upload_cmd`) and
X (`X_USER_TOKEN`, `X_REFRESH_TOKEN`, `X_CLIENT_ID`). All are optional warnings in
`doctor`; see the `[instagram]` / `[x]` comments in `config.toml` and `README.md`.

Hardware/OS: developed and verified on macOS arm64 (Apple Silicon, M1 Pro); the
Python, ffmpeg and Pillow code is portable, whisper.cpp works on Linux too. ASR
throughput reference: ~13–16× realtime on M1 Pro (measured: 149 min → 543 s; budget 7–11 min per 2.5 h show); sizing:
`models/ggml-large-v3-turbo.bin` = 1.6 GB, one episode's `audio.wav` ~200–275 MB
(deleted after select by `backfill`), rendered clip 20–125 MB per 1–5 min clip.

## Install

```bash
# 1. system tools (macOS)
brew install ffmpeg whisper.cpp
command -v ffmpeg ffprobe whisper-cli      # all three must resolve

# 2. whisper model (~1.6 GB, resumable via -C -)
mkdir -p models
curl -L -C - -o models/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
ls -l models/ggml-large-v3-turbo.bin       # expect 1,624,555,275 bytes

# 3. Python env (3.12+; runtime dependency is Pillow only)
python3 -m venv .venv
.venv/bin/pip install Pillow pytest ruff   # pytest/ruff are dev-only
```

On Linux swap step 1 for `apt install ffmpeg` and build whisper.cpp from source
(`make` gives `build/bin/whisper-cli`, put it on `PATH`); otherwise identical.
If you use another whisper model, update `[asr] model` in `config.toml`.

## Configure

1. **Secrets.** Two files, mode `0600`, created by you (never committed, never printed):
   You need a subscription/login on `americafirst.plus` — the RSS URL carries a
   read-only feed token, the cookie authenticates the members-only watch pages that
   mint the signed HLS video URLs. Both are obtained from your own browser session
   (developer tools → Network → the RSS request URL; the site's `Cookie` header),
   never from a file in this repo.
   - `~/.config/clipper/afp_rss_url` — one line: the member RSS feed URL (tokenized)
   - `~/.config/clipper/afp_cookie` — one line: the site session cookie
   Environment overrides: `AFP_RSS_URL`, `AFP_COOKIE`.
   `clip.py` reads them; signed CDN URLs are never stored with tokens (`data/feed.xml`
   is token-stripped, `data/<ep>/urls.json` is written `0600`). Do not echo any of
   these values in logs, commits, or chat. `doctor` prints only status codes,
   byte counts, and `has_token`.
   ```bash
   install -d -m 700 ~/.config/clipper
   ( umask 077; printf '%s\n' '<url>' > ~/.config/clipper/afp_rss_url )
   ( umask 077; printf '%s\n' '<cookie>' > ~/.config/clipper/afp_cookie )
   stat -f "%Sp %N" ~/.config/clipper/afp_*
   ```
2. **LLM key.** `export OPENROUTER_API_KEY=...` or put the key in the file named by
   `[llm] api_key_file` (default `~/openrouter/apikey.txt`).
3. **Platform credentials (optional until publishing).** See the table in `README.md`;
   all are read from env or `config.toml` (`IG_TOKEN`, `X_USER_TOKEN`,
   `X_REFRESH_TOKEN`, `X_CLIENT_ID`, `instagram.public_base` or `instagram.upload_cmd`).
4. **Check.**
   ```bash
   .venv/bin/python clip.py doctor        # exit 0 unless a check fails; --json for machines
   ```
   `warn` (missing publish tokens) does not fail. A `fail` on `afp_cookie` means
   expired/invalid: refresh the cookie file; a file-mode error means `chmod 600`.

## Commands

```bash
.venv/bin/python clip.py discover [--pages 1]        # catalog → episodes table
.venv/bin/python clip.py ingest  --episode N [--force]   # audio → words.json
.venv/bin/python clip.py select  --episode N [--top N]   # words → candidate clips
.venv/bin/python clip.py render  --episode N [--top N] [--force] | --clip EP:START
.venv/bin/python clip.py publish --clip EP:START [--live] [--platform instagram|x|all]
.venv/bin/python clip.py run [--episode N] [--top N] [--publish] [--live]
.venv/bin/python clip.py backfill [--from-ep A] [--to-ep B] [--limit N|0] \
    [--order newest|oldest] [--interval 4] [--render N] [--dry-run] [--yes]
.venv/bin/python clip.py feed --serve [--port 8787]
.venv/bin/python clip.py doctor [--json]
```

- `publish` without `--live` is a dry run that prints the requests. `run --publish`
  is also dry unless `--live` is given.
- `run` with no `--episode` runs `discover` then picks the newest episode whose
  status is still `new`. `run --publish` publishes every already-rendered clip of
  that episode (rows with a remote id are skipped), not only clips rendered this run.
- `backfill` processes `status='new'` episodes in range; failures go back to `new`
  with `error` set and are retried next run; three auth-shaped failures in a row
  (401/403/paywall/sign-in/expired) stop the run with the fix line. Always
  `--dry-run` first; the source rate-limits near ~30 req/min so keep `--interval` ≥ 4.
  `audio.wav` is deleted after select unless `--render N > 0`.
- Clip ids are `<episode>:<start-seconds-int>`; `state.db` `clips.status` is
  `candidate` → `rendered` → `posted`/etc. `posts` keys are `(clip_id, platform)`.
- `export_postline.py` is optional external integration; it is a no-op if you do not
  run that scheduler. Ignore `[publish]` direct posting if you use it.

## Source facts the code depends on (do not rediscover)

- Rumble feed is HTTP 410. Livestream is on Kick (`kick.com/api/v2/channels/nickfuentes`).
- `americafirst.plus` SSR catalog has all episodes (id, date, duration, slug).
  `/watch/<slug>` with the cookie yields signed HLS manifests with 1080/720/480/360p
  **and an audio-only rendition**. `afplus.signed_urls(slug)` returns them; range
  extraction with `ffmpeg -ss/-t` on the manifest is cheap — never download a full
  show for one clip.
- **Timestamps differ between sources.** Archive transcript browsers index the full
  stream including pre-show; the RSS audio (`audio.wav`, `words.json`) is show-only.
  Align by locating a phrase in `words.json` (or subtracting pre-show length), not by
  copying a web transcript timestamp. Ep 1748: site 03:51:32 = audio 4073.5 s.
- `words.json` is a list of `{text, start, end}` (seconds). `asr.boundaries(words)`
  returns sorted word indices where sentences start; its last element is a sentinel
  `len(words)` — iterate only up to `len(b)-1`. `asr.sentence_spans(words)` gives
  `{start, end, text}` spans directly.
- Snap picks with the same boundary logic as `select_clips` (sentence punctuation +
  capital, or ≥0.7 s pause) so clips never start mid-sentence.
- `render` needs the HLS master URL from `data/<ep>/urls.json` (written by `ingest`);
  re-run `ingest` if those URLs expired.

## Agent rules

- Treat `~/.config/clipper/*`, env keys, cookies, and signed URLs as secrets: never
  print them; only status/byte counts. Keep files `0600`; newly created secret-bearing
  files (`urls.json`) must stay `0600`.
- Run `doctor` before a batch; stop and report if a check fails rather than looping on
  auth errors.
- Use `--dry-run` / non-`--live` before any publish. Publishing is irreversible for
  the `posts` row once a remote id exists.
- Cheap and safe to repeat: `discover`, `doctor`, `select` (reads `words.json`; LLM
  cost ~cents), `backfill --dry-run`. Expensive: `ingest` (ASR ~10 min/2.5 h show),
  `render` (~1–4 min/clip). Very slow: backfill over many episodes — run with
  `--limit`, keep it resumable.
- `clip.py ingest`/`select`/`render` are idempotent per episode unless `--force`.
  `backfill` never renders unless asked.
- Don't commit `data/`, `media/`, `models/`, `state.db`, `.venv/`, or any secret.
- Want a topic-specific clip instead of top picks? There is no `find --query` yet:
  load `data/<ep>/words.json` (or `blocks.json` if present from `select`), ask your
  LLM which block matches, snap with `asr.boundaries`, insert into `clips`
  (`store.save_clips`), then `clip.py render --clip <id>`. Reuse `blocks.json` to
  avoid re-segmenting; episode topic blocks were scored when `select` last ran.

## Dev / tests

```bash
.venv/bin/python -m pytest -q          # 32 tests, no network
.venv/bin/ruff check .                 # project ruff.toml (E4,E7,E9,F)
```

Tests monkeypatch network (`afplus.probe`, `urllib.request`) and use temp paths via
`tests/conftest.py`. Keep them network-free. Before claiming an end-to-end works,
`doctor` + `backfill --dry-run` are the fast checks; a real one uses a short episode.

## Troubleshooting

| symptom | cause / fix |
|---|---|
| `doctor`: `afp_cookie` fail "expired or invalid" | cookie rotated; refresh the `afp_cookie` file (keep 0600). `watch page HTTP 403`. |
| `doctor`: mode `644` | `chmod 600 ~/.config/clipper/afp_cookie` |
| `ingest`: 404/403 from CDN | signed URL expired; re-run `ingest --force` (only re-mints URLs if needed) or delete `data/<ep>/urls.json` |
| `select`: 429 | endpoint throttling; `[llm] parallel` lower (default 4), re-run — it retries |
| `render`: no captions/font | Pillow fallback font path; check `captions.py` font list |
| `publish` validation error | check platform limits in README ("Known limits") and the response body; dry-run first |
| `export_postline.py` connection refused | that external scheduler is not running; optional |

## Not included

`data/`, `media/`, `models/` (the whisper model is ~1.6 GB, download separately),
`.venv/`, `state.db`, and the Postline scheduler app (`~/publisher`). The plist
uses `/Users/you/clipper` — replace `you` and the label with your username, and
`mkdir -p logs` (the plist writes `logs/run.log`), before loading it with
`launchctl`.
