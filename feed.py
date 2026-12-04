"""
NBA Edge live feed.

Copies ESPN's live NBA scores and box scores into one JSON file, nba_live.json, on the `feed`
branch of this repository, about once a minute while games are on. The NBA Edge site's scheduled
runs read that file from raw.githubusercontent.com, because they cannot reach ESPN themselves.

    python feed.py --minutes 350               poll for up to 350 minutes and publish (the Action)
    python feed.py --once --out nba_live.json  one poll written to a file, nothing published (a test)

Standard library only. Public data only; no secrets. The `feed` branch always holds a single
commit, replaced on every publish, so the repository does not grow.

File format (schema 1):
  fetched_at   UTC time of the poll that produced the file
  games        every game of the Eastern-time day polled (and of the day before, until 10 a.m. Eastern):
                 id (ESPN event id), start, away, home (ESPN abbreviations), away_name, home_name,
                 state (pre / in / post), status (ESPN status name, e.g. STATUS_HALFTIME), detail,
                 period, clock, away_score, home_score
               and, for games under way or finished, from the game's own box score (one snapshot,
               so the score and the player lines agree): box_at and players, one entry per player
               who has played: team, id (ESPN athlete id), name, starter, min, pts, reb, ast, fg3m,
               stl, blk, pf
  errors       anything that could not be read in that poll
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={d}"
SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={id}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; nba-edge-live-feed)", "Accept": "application/json"}
POLL_S = 60            # seconds between polls while a game is on or about to start
IDLE_S = 300           # seconds between polls otherwise
SOON_MIN = 90          # a game starting within this many minutes counts as about to start
REREAD_FINAL_MIN = 20  # a finished game's box score is re-read for this long (late stat corrections), then kept
ET = ZoneInfo("America/New_York")
# ESPN box-score columns, by key and by label (the column order has changed over the years)
COLS = {"min": ("minutes", "MIN"), "pts": ("points", "PTS"), "reb": ("rebounds", "REB"), "ast": ("assists", "AST"),
        "fg3m": ("threePointFieldGoalsMade-threePointFieldGoalsAttempted", "3PT"), "stl": ("steals", "STL"),
        "blk": ("blocks", "BLK"), "pf": ("fouls", "PF")}


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def when(s):
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def get(url: str, tries: int = 3):
    err = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - network hiccups are retried, then reported in the file
            err = e
            time.sleep(2 + 3 * i)
    raise err


def days_to_poll(now: datetime):
    """The Eastern-time day, and the day before until 10 a.m. Eastern (late games end after midnight)."""
    et = now.astimezone(ET)
    days = [et.strftime("%Y%m%d")]
    if et.hour < 10:
        days.insert(0, (et - timedelta(days=1)).strftime("%Y%m%d"))
    return days


def _score(c):
    try:
        return int(float(c.get("score")))
    except (TypeError, ValueError):
        return None


def game_fields(comp: dict, status: dict) -> dict:
    """Teams, status and score from one ESPN competition (scoreboard event or summary header)."""
    side = {c.get("homeAway"): c for c in comp.get("competitors", [])}
    t = status.get("type") or {}
    out = {"state": t.get("state"), "status": t.get("name"), "detail": t.get("detail") or t.get("shortDetail"),
           "period": status.get("period"), "clock": status.get("displayClock")}
    for s in ("away", "home"):
        c = side.get(s) or {}
        team = c.get("team") or {}
        out[s] = team.get("abbreviation")
        out[f"{s}_name"] = team.get("displayName")
        out[f"{s}_score"] = _score(c)
    return out


def players(summary: dict) -> list:
    """One entry per player who has played, from an ESPN summary's box score."""
    out = []
    for tb in (summary.get("boxscore") or {}).get("players") or []:
        team = (tb.get("team") or {}).get("abbreviation")
        for blk in tb.get("statistics") or []:
            keys, labels = blk.get("keys") or [], blk.get("names") or blk.get("labels") or []
            idx = {}
            for stat, (key, label) in COLS.items():
                idx[stat] = keys.index(key) if key in keys else (labels.index(label) if label in labels else None)
            for a in blk.get("athletes") or []:
                stats = a.get("stats") or []
                if a.get("didNotPlay") or not stats:
                    continue

                def val(stat):
                    i = idx[stat]
                    if i is None or i >= len(stats):
                        return None
                    v = str(stats[i]).split("-")[0].strip()   # "2-5" is 2 made of 5
                    try:
                        return int(float(v))
                    except ValueError:
                        return None                            # "--" and the like
                ath = a.get("athlete") or {}
                rec = {"team": team, "id": str(ath.get("id") or ""), "name": ath.get("displayName"), "starter": bool(a.get("starter"))}
                rec.update({stat: val(stat) for stat in COLS})
                if rec["pts"] is None:                          # no usable line (a player who has not played)
                    continue
                out.append(rec)
    return out


def poll(memory: dict) -> dict:
    now = datetime.now(timezone.utc)
    games, errors = [], []
    for day in days_to_poll(now):
        try:
            sb = get(SCOREBOARD.format(d=day))
        except Exception as e:  # noqa: BLE001
            errors.append(f"scoreboard {day}: {type(e).__name__}: {e}")
            continue
        for ev in sb.get("events", []):
            try:
                comp = ev["competitions"][0]
                g = {"id": str(ev["id"]), "start": ev.get("date"), "day": day}
                g.update(game_fields(comp, comp.get("status") or ev.get("status") or {}))
                games.append(g)
            except Exception as e:  # noqa: BLE001
                errors.append(f"event {ev.get('id')}: {type(e).__name__}: {e}")
    for g in games:
        if g["state"] == "in":
            memory["in_seen"].add(g["id"])
        if g["state"] not in ("in", "post"):
            continue
        kept = memory["final"].get(g["id"])
        if g["state"] == "post" and kept:
            g.update(kept)
            continue
        try:
            s = get(SUMMARY.format(id=g["id"]))
            hdr = ((s.get("header") or {}).get("competitions") or [None])[0]
            if hdr:
                g.update(game_fields(hdr, hdr.get("status") or {}))   # the box score's own score and clock
            g["players"] = players(s)
            g["box_at"] = iso(now)
        except Exception as e:  # noqa: BLE001
            errors.append(f"box score {g['id']}: {type(e).__name__}: {e}")
            continue
        if g["state"] == "post":
            # a game that ended while this run watched it is re-read for a while (late stat corrections);
            # one that had already ended when the run started is read once
            first = memory["post_seen"].setdefault(g["id"], now) if g["id"] in memory["in_seen"] else None
            if first is None or now - first >= timedelta(minutes=REREAD_FINAL_MIN):
                memory["final"][g["id"]] = {k: g[k] for k in g if k not in ("id", "start", "day")}
    return {"schema": 1, "source": "ESPN site API (site.api.espn.com), copied by github.com Actions",
            "fetched_at": iso(now), "days": days_to_poll(now), "games": games, "errors": errors}


class Publisher:
    """Keeps nba_live.json as the single commit of the `feed` branch."""

    def __init__(self, repo_dir: Path):
        self.dir = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "nba-edge-feed"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.committed = False
        # In the Action: push with the token GitHub gives this run (GH_TOKEN, set in feed.yml).
        # Elsewhere (a local test): push to the checkout's own origin.
        self.token, repo = os.environ.get("GH_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
        if self.token and repo:
            url = f"https://x-access-token:{self.token}@github.com/{repo}.git"
        else:
            url = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=repo_dir,
                                 capture_output=True, text=True).stdout.strip()
        self.git("init", "-q")
        self.git("remote", "add", "origin", url)
        self.git("config", "user.name", "nba-edge-live-feed")
        self.git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.dir, check=True, capture_output=True, text=True)

    def publish(self, doc: dict):
        (self.dir / "nba_live.json").write_text(json.dumps(doc, separators=(",", ":")))
        self.git("add", "nba_live.json")
        self.git("commit", "-q", *(["--amend"] if self.committed else []), "-m", f"feed {doc['fetched_at']}")
        self.committed = True
        self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/feed")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=350)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--out", default="nba_live.json")
    a = ap.parse_args(argv)
    memory = {"final": {}, "post_seen": {}, "in_seen": set()}
    if a.once:
        doc = poll(memory)
        Path(a.out).write_text(json.dumps(doc, indent=1))
        print(f"{len(doc['games'])} games, {sum(len(g.get('players', [])) for g in doc['games'])} player lines, errors: {doc['errors']}")
        return 0
    pub = Publisher(Path.cwd())
    end = time.time() + a.minutes * 60
    last_body = None
    while True:
        doc = poll(memory)
        now = datetime.now(timezone.utc)
        live = any(g["state"] == "in" for g in doc["games"])
        just_final = any(now - t < timedelta(minutes=REREAD_FINAL_MIN + 5) for t in memory["post_seen"].values())
        starts = [when(g["start"]) for g in doc["games"] if g["state"] == "pre" and when(g["start"])]
        soon = any(t - now <= timedelta(minutes=SOON_MIN) for t in starts)
        later = any(t.timestamp() < end for t in starts)            # a game tips before this run ends
        body = json.dumps({k: v for k, v in doc.items() if k != "fetched_at"}, sort_keys=True)
        # while a game is on the file is republished every poll, so its time stamp shows it is current
        if live or just_final or body != last_body:
            try:
                pub.publish(doc)
                last_body = body
                print(f"{doc['fetched_at']} published: {sum(g['state'] == 'in' for g in doc['games'])} in play, "
                      f"{len(doc['errors'])} errors", flush=True)
            except subprocess.CalledProcessError as e:
                err = (e.stderr or "").replace(pub.token, "***") if pub.token else (e.stderr or "")
                print(f"{doc['fetched_at']} publish failed: {err}", flush=True)
        if not (live or soon or just_final or later):
            print("No game in play or due before this run ends; stopping.", flush=True)
            return 0
        wait = POLL_S if (live or soon or just_final) else IDLE_S
        if time.time() + wait >= end:
            print("Time budget reached; stopping.", flush=True)
            return 0
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
