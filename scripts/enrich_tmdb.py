#!/usr/bin/env python3
"""Enrich already public Culture OS feeds without changing editorial metadata."""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import unittest
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

API = "https://api.themoviedb.org/3"
IMAGE = "https://image.tmdb.org/t/p"

# Curated identifiers for ambiguous titles, keyed by type, normalized title and year.
IMDB_OVERRIDES = {
    ("tv", "thediplomat", "2023"): "tt17491088",
    ("movie", "aftersun", "2022"): "tt19770238",
    ("movie", "pastlives", "2023"): "tt13238346",
}

def imdb_id(item, kind):
    for field in ("imdbID", "imdbId", "imdb_id"):
        value = str(item.get(field) or "")
        if re.fullmatch(r"tt[0-9]+", value):
            return value
    return IMDB_OVERRIDES.get((kind, normalize(item.get("title", "")), str(item.get("year"))))


def normalize(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value)).casefold() if c.isalnum())

def media_type(item):
    explicit = str(item.get("mediaType") or item.get("type") or item.get("kind") or "").lower()
    if explicit in {"tv", "series", "serie", "serien"}:
        return "tv"
    if explicit in {"movie", "film", "filme"}:
        return "movie"
    if item.get("seasons") is not None:
        return "tv"
    if str(item.get("mcPath", "")).startswith("tv/"):
        return "tv"
    if str(item.get("mcPath", "")).startswith("movie/"):
        return "movie"
    return "movie"

def select_match(results, title, year, kind):
    names = ("name", "original_name") if kind == "tv" else ("title", "original_title")
    date = "first_air_date" if kind == "tv" else "release_date"
    wanted = normalize(title)
    exact = {r["id"]: r for r in results if isinstance(r.get("id"), int)
             and not r.get("adult") and wanted
             and any(normalize(r.get(n) or "") == wanted for n in names)
             and str(r.get(date) or "")[:4] == str(year)}
    return next(iter(exact.values())) if len(exact) == 1 else None

class TMDB:
    def __init__(self, token):
        if not token:
            raise RuntimeError("Missing TMDB_ACCESS_TOKEN")
        self.token = token

    def get(self, endpoint, **params):
        url = API + endpoint + ("?" + urlencode(params) if params else "")
        for attempt in range(4):
            request = Request(url, headers={"Authorization": "Bearer " + self.token,
                                           "Accept": "application/json"})
            try:
                with urlopen(request, timeout=25) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504} or attempt == 3:
                    raise RuntimeError("TMDB HTTP " + str(error.code)) from None
                retry = error.headers.get("Retry-After", "")
                time.sleep(min(60, max(1, int(retry))) if retry.isdigit() else 2 ** attempt)
            except (URLError, TimeoutError):
                if attempt == 3:
                    raise RuntimeError("TMDB network error") from None
                time.sleep(2 ** attempt)

    def find_imdb(self, external_id, kind):
        result = self.get("/find/" + external_id, external_source="imdb_id", language="en-US")
        key = "tv_results" if kind == "tv" else "movie_results"
        candidates = {r["id"]: r for r in result.get(key, [])
                      if isinstance(r.get("id"), int) and not r.get("adult")}
        return next(iter(candidates.values())) if len(candidates) == 1 else None

    def match(self, item, kind):
        title, year = item.get("title"), item.get("year")
        if not title or not re.fullmatch(r"[0-9]{4}", str(year)):
            return None
        found = {}
        for lang in ("en-US", "de-DE"):
            params = {"query": title, "language": lang, "include_adult": "false",
                      "first_air_date_year" if kind == "tv" else "year": year}
            first = self.get("/search/" + kind, **params, page=1)
            pages = int(first.get("total_pages", 0))
            if pages > 5:
                return None
            for result in first.get("results", []):
                found[result["id"]] = result
            for page in range(2, pages + 1):
                for result in self.get("/search/" + kind, **params, page=page).get("results", []):
                    found[result["id"]] = result
            # Keep each language's titles for exact-match comparison.
            exact = [r for r in found.values() if select_match([r], title, year, kind)]
            if lang == "en-US":
                english_exact = exact
        candidates = {r["id"]: r for r in english_exact + exact}
        if len(candidates) == 1:
            return next(iter(candidates.values()))
        # Never use popularity or runtime alone to resolve ambiguous titles.
        creator = normalize(item.get("creator") or item.get("director") or "")
        if not creator or not 1 < len(candidates) <= 10:
            return None
        verified = []
        for candidate in candidates.values():
            details = self.get("/" + kind + "/" + str(candidate["id"]),
                               language="en-US", append_to_response="credits")
            people = details.get("created_by", []) if kind == "tv" else [
                p for p in details.get("credits", {}).get("crew", [])
                if p.get("job") == "Director"]
            if any(normalize(p.get("name", "")) == creator for p in people):
                verified.append(details)
        return verified[0] if len(verified) == 1 else None

def apply_images(item, match, kind):
    updated = dict(item)
    updated["tmdbID"] = match["id"]
    updated["tmdbMediaType"] = kind
    for source, field, url_field, size in [
        ("poster_path", "tmdbPosterPath", "posterURL", "w500"),
        ("backdrop_path", "tmdbBackdropPath", "backdropURL", "w1280"),
    ]:
        path = match.get(source)
        if isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_-]+\.[A-Za-z0-9]+", path):
            updated[field] = path
            updated[url_field] = IMAGE + "/" + size + path
    return updated

def enrich_feed(feed, client):
    if not isinstance(feed, dict) or not isinstance(feed.get("items"), list):
        raise ValueError("Invalid feed schema")
    items, matched, missing = [], 0, []
    for item in feed["items"]:
        kind = media_type(item)
        known_id = item.get("tmdbID")
        external_id = imdb_id(item, kind)
        if isinstance(known_id, int) and known_id > 0 and item.get("tmdbMediaType") == kind:
            match = client.get("/" + kind + "/" + str(known_id), language="en-US",
                               append_to_response="external_ids")
        elif external_id:
            # Explicit IMDb IDs take priority over title guesses; a missing result remains unresolved.
            match = client.find_imdb(external_id, kind)
        else:
            match = client.match(item, kind)
        if match:
            if "external_ids" not in match:
                match = client.get("/" + kind + "/" + str(match["id"]), language="en-US",
                                   append_to_response="external_ids")
            resolved_imdb = match.get("external_ids", {}).get("imdb_id") or match.get("imdb_id")
            if external_id and resolved_imdb != external_id:
                items.append(item)
                missing.append(str(item.get("id", "unknown")))
                continue
            updated = apply_images(item, match, kind)
            if isinstance(resolved_imdb, str) and re.fullmatch(r"tt[0-9]+", resolved_imdb):
                updated["imdbID"] = resolved_imdb
            items.append(updated)
            matched += 1
        else:
            items.append(item)
            missing.append(str(item.get("id", "unknown")))
    print(f"Matched {matched}/{len(items)}; unresolved: {', '.join(missing) or 'none'}")
    return dict(feed, items=items)

class Tests(unittest.TestCase):
    def test_exact_year(self):
        rows = [{"id": 1, "name": "The Office", "first_air_date": "2005-01-01"},
                {"id": 2, "name": "The Office", "first_air_date": "2001-01-01"}]
        self.assertEqual(select_match(rows, "The Office", 2005, "tv")["id"], 1)
        self.assertIsNone(select_match(rows, "The Office", 2004, "tv"))
        self.assertIsNone(select_match(rows + [dict(rows[0], id=3)], "The Office", 2005, "tv"))

    def test_media(self):
        self.assertEqual(media_type({"seasons": 1}), "tv")
        self.assertEqual(media_type({"mcPath": "movie/aftersun"}), "movie")

    def test_preserve(self):
        row = {"id": "test", "posterPath": "legacy", "imdb": "8,0", "posterURL": "old"}
        out = apply_images(row, {"id": 9, "poster_path": "/x.jpg", "backdrop_path": None}, "tv")
        self.assertEqual(out["posterURL"], IMAGE + "/w500/x.jpg")
        self.assertEqual(out["posterPath"], "legacy")
        self.assertEqual(out["imdb"], "8,0")
        self.assertEqual(row["posterURL"], "old")
        self.assertEqual(apply_images(row, {"id": 9}, "tv")["posterURL"], "old")

    def test_imdb_override(self):
        self.assertEqual(imdb_id({"title": "The Diplomat", "year": 2023}, "tv"), "tt17491088")
        self.assertIsNone(imdb_id({"title": "The Diplomat", "year": 2022}, "tv"))
        self.assertEqual(imdb_id({"title": "The Diplomat", "year": 2023, "imdbID": "tt123"}, "tv"), "tt123")

    def test_find_imdb(self):
        client = TMDB("test")
        client.get = lambda *a, **k: {"tv_results": [{"id": 123}], "movie_results": [{"id": 456}]}
        self.assertEqual(client.find_imdb("tt123", "tv")["id"], 123)
        self.assertEqual(client.find_imdb("tt123", "movie")["id"], 456)

    def test_unmatched(self):
        class Fake:
            def match(self, item, kind):
                return None
        feed = {"edition": "test", "items": [{"id": "x", "title": "X", "year": 2000}]}
        self.assertEqual(enrich_feed(feed, Fake()), feed)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
    try:
        client = TMDB(os.environ.get("TMDB_ACCESS_TOKEN"))
        outputs = []
        for name in args.files:
            path = Path(name)
            old = json.loads(path.read_text(encoding="utf-8"))
            new = enrich_feed(old, client)
            if new != old:
                outputs.append((path, json.dumps(new, ensure_ascii=False, indent=2) + "\n"))
        for path, data in outputs:
            path.write_text(data, encoding="utf-8")
    except (RuntimeError, ValueError, OSError) as exc:
        # Never output request headers, tokens, or exception tracebacks.
        print("TMDB enrichment failed: " + type(exc).__name__, file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
