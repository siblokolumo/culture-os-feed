#!/usr/bin/env python3
"""Sync private series catalog directly from TMDB to Google Sheets; never publish catalog data."""
import datetime as dt
import json
import os
import re
import sys
import time
from urllib.parse import quote

from enrich_tmdb import TMDB

TAB = "'Serien-Katalog'"
FIELDS = ["TMDB-ID", "TMDB Poster-Pfad", "TMDB Backdrop-Pfad", "TMDB Originaltitel",
          "TMDB Genres", "Originalsprache", "TMDB Keywords", "TMDB Sync (UTC)",
          "TMDB Abgleichstatus"]

def pad(row):
    return (list(row) + [""] * 19)[:19]

def resolve(client, row):
    old = pad(row)[10:19]
    external = str(row[8])
    if not re.fullmatch(r"tt[0-9]+", external):
        return old[:8] + ["REVIEW"]
    result = client.find_imdb(external, "tv")
    if not result:
        return old[:8] + ["REVIEW"]
    details = client.get("/tv/" + str(result["id"]), language="en-US",
                         append_to_response="external_ids,keywords")
    if details.get("external_ids", {}).get("imdb_id") != external:
        return old[:8] + ["REVIEW"]
    if old[0] and str(old[0]) != str(details["id"]):
        return old[:8] + ["REVIEW"]
    keywords = details.get("keywords", {}).get("results", [])
    values = [details["id"], details.get("poster_path"), details.get("backdrop_path"),
              details.get("original_name"),
              ", ".join(g["name"] for g in details.get("genres", []) if g.get("name")),
              details.get("original_language"),
              ", ".join(k["name"] for k in keywords if k.get("name")),
              dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "MATCHED" if details.get("poster_path") and details.get("backdrop_path") else "PARTIAL"]
    # Preserve known values if TMDB has no new value.
    return [v if v is not None and v != "" else old[i] for i, v in enumerate(values)]

class Sheets:
    def __init__(self):
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        credentials = Credentials.from_service_account_info(
            json.loads(os.environ["GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON"]),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.session = AuthorizedSession(credentials)
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + quote(os.environ["CULTURE_SHEET_ID"], safe="")

    def get(self, a1):
        response = self.session.get(self.base + "/values/" + quote(a1, safe=""),
                                    params={"valueRenderOption":"UNFORMATTED_VALUE"}, timeout=60)
        response.raise_for_status()
        return response.json().get("values", [])

    def write(self, a1, rows):
        response = self.session.put(self.base + "/values/" + quote(a1, safe=""),
                                    params={"valueInputOption":"RAW"},
                                    json={"values":rows}, timeout=60)
        response.raise_for_status()

def sync():
    sheet = Sheets()
    client = TMDB(os.environ.get("TMDB_ACCESS_TOKEN"))
    rows = [pad(r) for r in sheet.get(TAB + "!A1:S")]
    if not rows or rows[0][8] != "IMDb-ID" or rows[0][10:19] != FIELDS:
        raise RuntimeError("Unexpected catalog schema")
    counts = {"MATCHED":0, "PARTIAL":0, "REVIEW":0, "SKIPPED":0}
    refresh = os.environ.get("REFRESH_ALL") == "true"
    for start in range(1, len(rows), 20):
        end = min(start + 20, len(rows))
        batch = rows[start:end]
        values = []
        changed = False
        for row in batch:
            existing = row[10:19]
            if not row[0] or (not refresh and existing[-1] == "MATCHED"):
                values.append(existing)
                counts["SKIPPED"] += 1
                continue
            new = resolve(client, row)
            values.append(new)
            changed |= new != existing
            counts[new[-1]] += 1
            time.sleep(0.08)
        if changed:
            # Abort if a user edits or sorts the affected rows during the API calls.
            current = [pad(r) for r in sheet.get(TAB + "!A" + str(start+1) + ":S" + str(end))]
            if current != batch:
                raise RuntimeError("Catalog changed during sync; rerun")
            sheet.write(TAB + "!K" + str(start+1) + ":S" + str(end), values)
    print("Catalog sync summary (counts only):", json.dumps(counts))

def self_test():
    class Fake:
        def find_imdb(self, external, kind):
            return {"id": 123}
        def get(self, *args, **kwargs):
            return {"id":123,"external_ids":{"imdb_id":"tt123"},"poster_path":"/p.jpg",
                    "backdrop_path":"/b.jpg","original_name":"Example","genres":[{"name":"Drama"}],
                    "original_language":"en","keywords":{"results":[{"name":"example"}]}}
    row = pad(["Example",2020,"","","","","","","tt123"])
    result = resolve(Fake(), row)
    assert result[:7] == [123,"/p.jpg","/b.jpg","Example","Drama","en","example"]
    assert result[-1] == "MATCHED"
    row[8] = ""
    assert resolve(Fake(), row)[-1] == "REVIEW"
    row[8] = "tt999"
    assert resolve(Fake(), row)[-1] == "REVIEW"
    print("Catalog matching tests passed.")

if __name__ == "__main__":
    try:
        if "--self-test" in sys.argv:
            self_test()
        else:
            sync()
    except Exception as exc:
        # Logs are public: never print titles, row contents, URLs, credentials or tracebacks.
        print("Catalog sync failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
