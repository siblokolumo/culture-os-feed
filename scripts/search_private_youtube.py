#!/usr/bin/env python3
"""Find missing season-one trailers via YouTube, privately. No public catalog output."""
import collections
import datetime as dt
import json
import os
import re
import sys
import time
import unicodedata
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from sync_private_catalog import Sheets, catalog_year, minimum_series_year
from sync_private_trailers import TAB, FIELDS, ID, FIRST, OTHER, EPISODE, SUBTITLED, pad

BAD = re.compile(r"\b(?:teaser|fan[\s-]*made|concept|reaction|review|recap|parody|compilation|opening credits|theme song|full episode|clip|promo compilation|tribute|behind the scenes|gameplay|remastered intro)\b", re.I)
OTHER_LANG = re.compile(r"\b(?:german|deutsch|deutsche|fran[cç]ais|french|espa[nñ]ol|spanish|italiano|italian|hindi|russian|portuguese|türkçe|trailer german|vostfr|vf|vo st|sottotitolato|legendado|sub español)\b", re.I)
TRAILER = re.compile(r"\btrailer\b", re.I)
YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
PREMIERE = re.compile(r"\b(?:series premiere|season premiere|pilot trailer|original trailer|launch trailer|first season)\b", re.I)
NETWORK = re.compile(r"\b(?:HBO|BBC|Netflix|FX Networks|AMC|Showtime|Prime Video|Amazon MGM|Apple TV|Hulu|Disney Plus|Paramount Plus|Peacock|NBC|CBS|ABC|PBS|ITV|Channel 4|Sony Pictures|Warner Bros|Universal Pictures|MGM|Lionsgate|Crunchyroll|Adult Swim|Comedy Central|Starz|Sky TV|Max)\b", re.I)

class Quota(Exception):
    pass

class YouTube:
    def __init__(self, key):
        if not key:
            raise RuntimeError("Missing YOUTUBE_API_KEY")
        self.key = key
    def get(self, endpoint, **params):
        url = "https://www.googleapis.com/youtube/v3/" + endpoint + "?" + urlencode(params)
        for attempt in range(3):
            try:
                # Header instead of query string; never print request/response.
                req = Request(url, headers={"X-Goog-Api-Key":self.key,"Accept":"application/json"})
                with urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except HTTPError as exc:
                try:
                    reasons = {e.get("reason") for e in json.load(exc).get("error",{}).get("errors",[])}
                except Exception:
                    reasons = set()
                if reasons & {"quotaExceeded","dailyLimitExceeded","dailyLimitExceededUnreg"}:
                    raise Quota() from None
                if exc.code not in {429,500,502,503,504} or attempt == 2:
                    raise RuntimeError("YouTube HTTP " + str(exc.code)) from None
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise RuntimeError("YouTube network error") from None
            time.sleep(2**attempt)
    def search(self, query):
        r = self.get("search", part="snippet", type="video", maxResults=25,
                     q=query, relevanceLanguage="en", regionCode="AT", safeSearch="none")
        ids = list(dict.fromkeys(x.get("id",{}).get("videoId","") for x in r.get("items",[])
                                if ID.fullmatch(x.get("id",{}).get("videoId",""))))
        if not ids:
            return []
        r = self.get("videos",part="snippet,contentDetails,status",id=",".join(ids))
        return r.get("items",[])

def norm(s):
    return " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD",str(s)).encode("ascii","ignore").decode().lower()))

def contains(text, name):
    return bool(name) and (" " + name + " ") in (" " + text + " ")

def english(code):
    return str(code or "").lower().split("-")[0].split("_")[0] == "en"

def duration(s):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",str(s))
    if not m:
        return 0
    h,mn,sec = (int(x or 0) for x in m.groups())
    return h*3600+mn*60+sec

def allowed(v):
    status = v.get("status",{})
    details = v.get("contentDetails",{})
    rr = details.get("regionRestriction",{})
    return (status.get("privacyStatus") == "public" and status.get("uploadStatus") == "processed"
            and ("allowed" not in rr or "AT" in rr["allowed"]) and "AT" not in rr.get("blocked",[])
            and details.get("contentRating",{}).get("ytRating") != "ytAgeRestricted"
            and 25 <= duration(details.get("duration")) <= 360
            and ID.fullmatch(str(v.get("id",""))))

def evaluate(v,row,ambiguous):
    if not allowed(v):
        return None
    s=v.get("snippet",{})
    title=str(s.get("title",""))
    description=str(s.get("description",""))[:3000]
    channel=str(s.get("channelTitle",""))
    if not TRAILER.search(title) or BAD.search(title) or OTHER.search(title) or EPISODE.search(title) or SUBTITLED.search(title) or OTHER_LANG.search(title):
        return None
    names={norm(row[0]),norm(row[13])}
    if not any(contains(norm(title),name) for name in names if name):
        return None
    year=int(row[1]) if str(row[1]).isdigit() else 0
    years={int(y) for y in YEAR.findall(title)}
    published=str(s.get("publishedAt",""))[:4]
    py=int(published) if published.isdigit() else 0
    explicit=bool(FIRST.search(title))
    year_match=bool(year and year in years)
    near=bool(year and py and year-1 <= py <= year)
    # A same-name remake needs positive version evidence, not popularity.
    if ambiguous and not (year_match or near):
        return None
    if years and year and not year_match and not near:
        return None
    # Require explicit first-season evidence or a premiere-period release.
    single=str(row[7])=="1"
    if not (explicit or single or near or (year_match and PREMIERE.search(title))):
        return None
    if not explicit and not single and not near and OTHER.search(description[:500]):
        return None
    audio=s.get("defaultAudioLanguage")
    lang=s.get("defaultLanguage")
    if audio and not english(audio):
        return None
    if lang and not english(lang) and not english(audio):
        return None
    audio_confirmed=english(audio)
    # Without the audio tag accept only original-English productions with
    # English trailer metadata and strong season/version evidence.
    if not audio_confirmed and (row[15]!="en" or not (explicit or near or (single and (year_match or english(lang))))):
        return None
    network=bool(NETWORK.search(channel))
    # Channel-name heuristic, not official-channel verification.
    source="YouTube: Audio-Metadaten EN" if audio_confirmed else "YouTube: Englisch plausibel, Tonspur ungeprueft"
    rank=(not network,not audio_confirmed,not explicit,not year_match,not near,
          "official" not in title.lower(),str(v["id"]))
    return rank,[v["id"],"en",source,title,"YOUTUBE_MATCHED"]

def select(videos,row,ambiguous):
    candidates=[c for v in videos if (c:=evaluate(v,row,ambiguous)) is not None]
    return min(candidates,key=lambda x:x[0])[1] if candidates else ["","","YouTube: kein sicherer Treffer","","YOUTUBE_REVIEW"]

def sync():
    sheet = Sheets()
    minimum_year = minimum_series_year(sheet)
    rows=[pad(r) for r in sheet.get(TAB+"!A1:X")]
    if not rows or rows[0][1] != "Erstes Jahr" or rows[0][8]!="IMDb-ID" or rows[0][10]!="TMDB-ID" or rows[0][19:24]!=FIELDS:
        raise RuntimeError("Unexpected catalog schema")
    client=YouTube(os.environ.get("YOUTUBE_API_KEY"))
    limit=min(95,max(1,int(os.environ.get("SEARCH_LIMIT","95"))))
    retry=os.environ.get("RETRY_REVIEW")=="true"
    duplicate=collections.Counter(norm(r[0]) for r in rows[1:] if r[0])
    counts=collections.Counter()
    searched=0
    stop=False
    for start in range(1,len(rows),10):
        end=min(start+10,len(rows))
        batch=rows[start:end]
        updates = []
        for number, row in enumerate(batch, start=start+1):
            old=row[19:24]
            new=old
            if (not stop and searched<limit and row[0] and catalog_year(row[1]) >= minimum_year
                    and not old[0] and
                    old[-1] in ({"REVIEW_TRAILER","YOUTUBE_REVIEW"} if retry else {"REVIEW_TRAILER"})):
                query=f'{row[0]} {row[1] or ""} {"season 1" if str(row[7])!="1" else ""} trailer English'
                try:
                    searched+=1
                    new=select(client.search(query),row,duplicate[norm(row[0])]>1)
                    counts[new[-1]]+=1
                except Quota:
                    stop=True
                    counts["QUOTA_REACHED"]+=1
                time.sleep(0.1)
            if new != old:
                updates.append((number, new))
        if updates:
            current=[pad(r) for r in sheet.get(TAB+"!A"+str(start+1)+":X"+str(end))]
            if current!=batch:
                raise RuntimeError("Catalog changed during search; rerun")
            sheet.write_rows(TAB, ("T", "X"), updates)
        if stop or searched>=limit:
            break
    print("YouTube search summary (counts only):",json.dumps(dict(counts)), "searches:", searched)

def self_test():
    row=pad(["Example Show",2020,"","","","","",3,"tt123","",123,"","","Example Show","","en"])
    def v(title="Example Show Season 1 Official Trailer",audio="en",**kw):
        return {"id":"abcdefghijk","snippet":{"title":title,"description":"","channelTitle":"HBO",
                "publishedAt":"2020-01-01","defaultAudioLanguage":audio},
                "status":{"privacyStatus":"public","uploadStatus":"processed"},
                "contentDetails":{"duration":"PT2M",**kw}}
    assert select([v()],row,False)[-1]=="YOUTUBE_MATCHED"
    assert select([v("Example Show Season 2 Trailer")],row,False)[-1]=="YOUTUBE_REVIEW"
    assert select([v(audio="de")],row,False)[-1]=="YOUTUBE_REVIEW"
    assert select([v("Example Show Season 1 Trailer English Subtitles")],row,False)[-1]=="YOUTUBE_REVIEW"
    assert select([v("Example Show Season 1 Fan Made Trailer")],row,False)[-1]=="YOUTUBE_REVIEW"
    assert select([v(regionRestriction={"blocked":["AT"]})],row,False)[-1]=="YOUTUBE_REVIEW"
    assert select([v()],row,True)[-1]=="YOUTUBE_MATCHED"
    row[15]="fr"
    assert select([v(audio="")],row,False)[-1]=="YOUTUBE_REVIEW"
    print("YouTube selection tests passed.")

if __name__=="__main__":
    try:
        if "--self-test" in sys.argv:
            self_test()
        else:
            sync()
    except Exception as exc:
        # Never disclose request URLs, private rows, or credentials.
        print("YouTube search failed:",type(exc).__name__,file=sys.stderr)
        sys.exit(1)
