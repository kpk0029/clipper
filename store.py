"""SQLite state. One row per episode and per candidate clip; idempotent stages."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

DB = Path(__file__).parent / "state.db"

SCHEMA = """
create table if not exists episodes (
  episode    integer primary key,
  slug       text not null,
  title      text not null,
  air_date   text not null,
  duration   real not null,
  category   text,
  audio_path text,
  words_path text,
  status     text not null default 'new',
  error      text,
  updated    real
);
create table if not exists clips (
  id           text primary key,       -- <episode>:<start-int>
  episode      integer not null,
  start        real not null,
  "end"        real not null,
  quote        text,
  why          text,
  score        real,
  title        text,
  caption_ig   text,
  caption_x    text,
  hashtags     text,
  status       text not null default 'candidate',
  render_path  text,
  ig_id        text,
  x_id         text,
  updated      real
);
create table if not exists posts (
  clip_id  text not null,
  platform text not null,
  remote_id text,
  url      text,
  at       real,
  error    text,
  primary key (clip_id, platform)
);
"""


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def upsert_episode(c: sqlite3.Connection, ep: dict) -> None:
    c.execute(
        """insert into episodes(episode,slug,title,air_date,duration,category,status,updated)
           values(:episode,:slug,:title,:air_date,:duration,:category,'new',:now)
           on conflict(episode) do update set
             slug=excluded.slug, title=excluded.title, air_date=excluded.air_date,
             duration=excluded.duration, category=excluded.category, updated=excluded.updated""",
        {**ep, "now": time.time()},
    )
    c.commit()


def set_episode(c: sqlite3.Connection, episode: int, **fields) -> None:
    fields["updated"] = time.time()
    sets = ", ".join(f'"{k}"=:{k}' for k in fields)
    c.execute(f"update episodes set {sets} where episode=:episode", {**fields, "episode": episode})
    c.commit()


def episode(c: sqlite3.Connection, episode: int) -> sqlite3.Row | None:
    return c.execute("select * from episodes where episode=?", (episode,)).fetchone()


def new_episodes(c: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return c.execute(
        "select * from episodes where status='new' order by air_date desc limit ?", (limit,)
    ).fetchall()


def save_clips(c: sqlite3.Connection, episode: int, clips: list[dict]) -> None:
    now = time.time()
    for k in clips:
        cid = f"{episode}:{int(round(k['start']))}"
        c.execute(
            """insert into clips(id,episode,start,"end",quote,why,score,title,caption_ig,
                                 caption_x,hashtags,status,updated)
               values(?,?,?,?,?,?,?,?,?,?,?,?,?)
               on conflict(id) do update set
                 "end"=excluded."end", quote=excluded.quote, why=excluded.why,
                 score=excluded.score, title=coalesce(excluded.title,clips.title),
                 caption_ig=coalesce(excluded.caption_ig,clips.caption_ig),
                 caption_x=coalesce(excluded.caption_x,clips.caption_x),
                 hashtags=coalesce(excluded.hashtags,clips.hashtags),
                 updated=excluded.updated""",
            (
                cid, episode, k["start"], k["end"], k.get("quote"), k.get("why"),
                k.get("score"), k.get("title"), k.get("caption_ig"), k.get("caption_x"),
                json.dumps(k.get("hashtags") or []), k.get("status", "candidate"), now,
            ),
        )
    c.commit()


def clips_for(c: sqlite3.Connection, episode: int, status: str | None = None) -> list[sqlite3.Row]:
    q = "select * from clips where episode=?"
    args: list = [episode]
    if status:
        q += " and status=?"
        args.append(status)
    return c.execute(q + " order by score desc", args).fetchall()
