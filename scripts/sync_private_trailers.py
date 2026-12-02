#!/usr/bin/env python3
"""Enrich private catalog with English-tagged YouTube trailers for season one.
Never publish catalog rows, titles, video IDs, or credentials in Actions logs.
TMDB video metadata is not a playback or audio-language verification.
"""
import datetime as dt
import json
import os
import re
import sys
import time

from enrich_tmdb import TMDB
from sync_private_catalog import Sheets, catalog_year, minimum_series_year

TAB = "'Serien-Katalog'"
FIELDS = ["YouTube Trailer-ID", "Trailer Sprache", "Trailer Quelle",
          "Trailer Titel", "Trailer Abgleichstatus"]
ID = re.compile(r"[A-Za-z0-9_-]{11}")
FIRST = re.compile(r"\b(?:season|series|staffel|saison)\s*0?1\b|\bs\s*0?1\b|\bfirst\s+(?:season|series)\b|\b(?:season|series)\s+one\b", re.I)
OTHER = re.compile(r"\b(?:season|series|staffel|saison)\s*(?:0*[2-9]|\d{2,}|two|three|four|five|six|seven|eight|nine|ten|ii|iii|iv|vi|vii|viii|ix|x)\b|\bs\s*(?:0*[2-9]|\d{2,})\b|\b(?:second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|final|last|new)\s+(?:season|series)\b", re.I)
EPISODE = re.compile(r"\b(?:episode|finale|midseason|mid-season|recap|previously on|s\d+e\d+)\b", re.I)
SUBTITLED = re.compile(r"\b(?:english\s+(?:subs?|subtitles?|subtitled)|eng\s+subs?|subtitled|subbed|subtitles?)\b", re.I)

def pad(row):
    return (list(row) + [""] * 24)[:24]

def date(value):
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None

def eligible(video):
    name = str(video.get("name") or "")
    return (video.get("site") == "YouTube" and video.get("type") == "Trailer"
            and video.get("iso_639_1") == "en"
            and ID.fullmatch(str(video.get("key") or ""))
            and not OTHER.search(name) and not EPISODE.search(name)
            and not SUBTITLED.search(name))

def rank(video, source):
    name = str(video.get("name") or "")
    return (not bool(video.get("official")), "dub" not in name.lower(),
            source != "TMDB Staffel 1", "official trailer" not in name.lower(),
            str(video.get("published_at") or "9999"), str(video["key"]))

def candidate(video, source):
    return [video["key"], "en", source, str(video.get("name") or ""), "MATCHED"]

def get_or_empty(client, path, **params):
    try:
        return client.get(path, **params)
    except RuntimeError as err:
        if str(err) == "TMDB HTTP 404":
            return {}
        raise

def resolve(client, row):
    imdb, tmdb = str(row[8]), str(row[10])
    if not re.fullmatch(r"tt\d+", imdb) or not re.fullmatch(r"[1-9]\d*", tmdb):
        return ["", "", "", "", "REVIEW_ID"]
    base = "/tv/" + tmdb
    # Verified IDs were previously matched by IMDb; never fuzzy-match a new title here.
    season = get_or_empty(client, base + "/season/1/videos",
                          language="en-US", include_video_language="en")
    candidates = [(v, "TMDB Staffel 1") for v in season.get("results", []) if eligible(v)]
    # An official season-one trailer needs no further lookup.
    if candidates and any(v.get("official") for v, _ in candidates):
        v, source = min(candidates, key=lambda x: rank(*x))
        return candidate(v, source)
    details = get_or_empty(client, base, language="en-US", append_to_response="videos,external_ids",
                           include_video_language="en")
    if details.get("external_ids", {}).get("imdb_id") != imdb:
        return ["", "", "", "", "REVIEW_ID"]
    premiere = date(details.get("first_air_date"))
    second = next((date(s.get("air_date")) for s in details.get("seasons", [])
                   if s.get("season_number") == 2), None)
    for v in details.get("videos", {}).get("results", []):
        if not eligible(v):
            continue
        name = str(v.get("name") or "")
        published = date(v.get("published_at"))
        if FIRST.search(name):
            source = "TMDB Serie: Staffel 1 benannt"
        elif details.get("number_of_seasons") == 1:
            source = "TMDB Serie: eine Staffel"
        elif (premiere and published
              and premiere - dt.timedelta(days=240) <= published <= premiere + dt.timedelta(days=30)
              and (second is None or published < second)):
            source = "TMDB Serie: Startzeitraum"
        else:
            continue
        candidates.append((v, source))
    if not candidates:
        return ["", "", "", "", "REVIEW_TRAILER"]
    v, source = min(candidates, key=lambda x: rank(*x))
    return candidate(v, source)

def sync():
    sheet = Sheets()
    minimum_year = minimum_series_year(sheet)
    client = TMDB(os.environ.get("TMDB_ACCESS_TOKEN"))
    rows = [pad(r) for r in sheet.get(TAB + "!A1:X")]
    if not rows or rows[0][1] != "Erstes Jahr" or rows[0][8] != "IMDb-ID" or rows[0][10] != "TMDB-ID" or rows[0][19:24] != FIELDS:
        raise RuntimeError("Unexpected catalog schema")
    counts = {"MATCHED":0, "REVIEW_ID":0, "REVIEW_TRAILER":0, "SKIPPED":0}
    refresh = os.environ.get("REFRESH_ALL") == "true"
    for start in range(1, len(rows), 20):
        end = min(start + 20, len(rows))
        batch = rows[start:end]
        updates = []
        for number, row in enumerate(batch, start=start+1):
            old = row[19:24]
            # Never overwrite manually verified entries.
            if (not row[0] or catalog_year(row[1]) < minimum_year or old[-1] == "MANUAL"
                or (not refresh and old[-1] == "MATCHED" and ID.fullmatch(str(old[0])) and old[1] == "en")):
                new = old
                counts["SKIPPED"] += 1
            else:
                new = resolve(client, row)
                # A temporary missing result must not remove a previously matched ID.
                if new[-1] != "MATCHED" and old[-1] == "MATCHED" and ID.fullmatch(str(old[0])) and old[1] == "en":
                    new = old
                    counts["SKIPPED"] += 1
                else:
                    counts[new[-1]] += 1
                time.sleep(0.10)
            if new != old:
                updates.append((number, new))
        if updates:
            current = [pad(r) for r in sheet.get(TAB + "!A" + str(start+1) + ":X" + str(end))]
            if current != batch:
                raise RuntimeError("Catalog changed during sync; rerun")
            sheet.write_rows(TAB, ("T", "X"), updates)
    print("Trailer sync summary (counts only):", json.dumps(counts))

def self_test():
    def video(key="abcdefghijk", name="Official Trailer", **kw):
        return dict({"key":key, "name":name, "iso_639_1":"en", "site":"YouTube",
                     "type":"Trailer", "official":True, "published_at":"2020-01-01T00:00:00Z"}, **kw)
    class Fake:
        def __init__(self, season, series, seasons=2, imdb="tt123"):
            self.season, self.series, self.seasons, self.imdb = season, series, seasons, imdb
        def get(self, path, **kwargs):
            if path.endswith("/season/1/videos"):
                return {"results":self.season}
            return {"external_ids":{"imdb_id":self.imdb}, "number_of_seasons":self.seasons,
                    "first_air_date":"2020-02-01", "seasons":[{"season_number":2,"air_date":"2021-02-01"}],
                    "videos":{"results":self.series}}
    row = pad(["Example",2020,"","","","","",2,"tt123","",123])
    assert resolve(Fake([video()],[]),row)[0] == "abcdefghijk"
    assert resolve(Fake([video(name="Season 2 Trailer")],[video(name="Season 3 Trailer")]),row)[-1] == "REVIEW_TRAILER"
    assert resolve(Fake([video(iso_639_1="de"),video(type="Teaser"),video(name="Trailer English subtitles")],[]),row)[-1] == "REVIEW_TRAILER"
    assert resolve(Fake([],[video(name="Season 1 Trailer",published_at="2024-01-01")]),row)[2] == "TMDB Serie: Staffel 1 benannt"
    assert resolve(Fake([],[video()]),row)[2] == "TMDB Serie: Startzeitraum"
    assert resolve(Fake([],[video(published_at="2023-01-01")]),row)[-1] == "REVIEW_TRAILER"
    assert resolve(Fake([],[video(published_at="2023-01-01")],seasons=1),row)[-1] == "MATCHED"
    assert resolve(Fake([],[video()],imdb="tt456"),row)[-1] == "REVIEW_ID"
    row[10] = ""
    assert resolve(Fake([],[]),row)[-1] == "REVIEW_ID"
    print("Trailer selection tests passed.")

if __name__ == "__main__":
    try:
        if "--self-test" in sys.argv:
            self_test()
        else:
            sync()
    except Exception as exc:
        print("Trailer sync failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
