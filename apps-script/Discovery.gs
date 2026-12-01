// Culture OS discovery module for Google Apps Script (V8).
// Integrate these functions into the existing authenticated dispatcher.
// No web-app entry point, credentials, spreadsheet ID, or private data in this file.
function cdNorm_(value) {
  const s = String(value == null ? "" : value).normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/&/g, " and ")
    .replace(/[^\p{L}\p{N}]/gu, "");
  return s === "truedetectives" ? "truedetective" : s;
}
function cdText_(value) { return value == null ? "" : String(value).trim(); }
function cdIMDb_(value) {
  const s = cdText_(value).toLowerCase();
  return /^tt[0-9]+$/.test(s) ? s : "";
}
function cdSeries_(value) {
  return ["serie", "serien", "tv", "series", "tvseries", "tvminiseries"].includes(cdNorm_(value));
}
function cdRows_(ss, name, headers) {
  const sheet = ss.getSheetByName(name);
  if (!sheet) throw Error("Missing required sheet: " + name);
  const values = sheet.getDataRange().getValues();
  const names = values.shift().map(cdText_);
  const indexes = headers.map(h => {
    const index = names.indexOf(h);
    if (index < 0) throw Error("Missing required column: " + h);
    return index;
  });
  return {sheet, rows: values.map((r, i) => ({
    row: i + 2, values: Object.fromEntries(headers.map((h, j) => [h, r[indexes[j]]]))
  })), indexes};
}
function cdCatalog_(ss) {
  const fields = ["Titel","Erstes Jahr","Letztes Jahr","Konsensus","IMDb","Genre",
    "Laufzeit (Min.)","Staffeln","IMDb-ID","Damn Fine TV Rang","TMDB-ID",
    "TMDB Poster-Pfad","TMDB Backdrop-Pfad","TMDB Originaltitel","TMDB Genres",
    "Originalsprache","TMDB Keywords","TMDB Sync (UTC)","TMDB Abgleichstatus"];
  return cdRows_(ss,"Serien-Katalog",fields).rows.filter(r => cdText_(r.values.Titel))
    .map(r => {
      const v = r.values, imdbID = cdIMDb_(v["IMDb-ID"]);
      const year = v["Erstes Jahr"] || null;
      const title = cdText_(v.Titel);
      const posterPath = cdText_(v["TMDB Poster-Pfad"]);
      const backdropPath = cdText_(v["TMDB Backdrop-Pfad"]);
      return {
        id: imdbID || "catalog:" + cdNorm_(title) + ":" + (year || "unknown"),
        imdbID, tmdbID: v["TMDB-ID"] || null, title, year,
        originalTitle: cdText_(v["TMDB Originaltitel"]), endYear: v["Letztes Jahr"] || null,
        imdb: cdText_(v.IMDb).replace(".", ","), genre: cdText_(v.Genre).replace(/,/g, " · "),
        runtime: v["Laufzeit (Min.)"] || null, seasons: v.Staffeln || null,
        tmdbPosterPath: posterPath, tmdbBackdropPath: backdropPath,
        posterURL: posterPath.startsWith("/") ? "https://image.tmdb.org/t/p/w500" + posterPath : "",
        backdropURL: backdropPath.startsWith("/") ? "https://image.tmdb.org/t/p/w1280" + backdropPath : "",
        tmdbMediaType: "tv"
      };
    });
}
function cdHistory_(ss) {
  return cdRows_(ss,"Historie",["Titel","Typ","Status","Bewertung"]).rows
    .map(r => r.values).filter(v => cdSeries_(v.Typ) && cdText_(v.Titel) &&
      (cdText_(v.Status) !== "" || cdText_(v.Bewertung) !== ""));
}
function cdSelection_(ss) {
  return cdRows_(ss,"Auswahl",["ID","Titel","Typ","Status","Titeldaten (JSON)","Aktualisiert","Gesperrt bis"]);
}
function cdIdentity_(v) {
  let data = {};
  try { data = JSON.parse(cdText_(v["Titeldaten (JSON)"]) || "{}") || {}; } catch (_) {}
  return {id: cdIMDb_(v.ID) || cdIMDb_(data.imdbID || data.imdbId || data.imdb_id),
          key: cdText_(v.ID), title: cdText_(v.Titel)};
}
function cdMatches_(item, identity) {
  if (identity.id && item.imdbID) return identity.id === item.imdbID;
  if (identity.key && item.id === identity.key) return true;
  const name = cdNorm_(identity.title);
  return !!name && [item.title,item.originalTitle].some(t => cdNorm_(t) === name);
}
function cdActive_(v, now) {
  const status = cdNorm_(v.Status);
  if (status !== "zuruckgestellt") return status !== "";
  const until = v["Gesperrt bis"];
  const timestamp = until instanceof Date ? until.getTime() : Date.parse(cdText_(until));
  // Malformed dates fail closed instead of silently overriding a user exclusion.
  return !Number.isFinite(timestamp) || timestamp > now;
}
function cdPick_(catalog, history, selections, current, count, now, random) {
  const excluded = new Set((current || []).map(String));
  const historyIds = history.map(v => ({title:v.Titel}));
  const active = selections.filter(v => cdSeries_(v.Typ) && cdActive_(v,now)).map(cdIdentity_);
  const unique = new Map();
  for (const item of catalog) {
    if (excluded.has(item.id) || historyIds.some(x => cdMatches_(item,x)) ||
        active.some(x => cdMatches_(item,x))) continue;
    if (!unique.has(item.id)) unique.set(item.id,item);
  }
  const pool = Array.from(unique.values());
  const n = Math.min(count,pool.length);
  for (let i=0;i<n;i++) {
    const j=i+Math.floor(random()*(pool.length-i));
    [pool[i],pool[j]]=[pool[j],pool[i]];
  }
  return pool.slice(0,n);
}
// Request current IDs from tvOS on every refresh; never silently repeat if fewer than five remain.
function cultureDiscoveryRefresh(ss, currentIds, count) {
  const n = count == null ? 5 : count;
  if (!Number.isInteger(n) || n < 1 || n > 5 || !Array.isArray(currentIds))
    throw Error("Invalid discovery request");
  return cdPick_(cdCatalog_(ss),cdHistory_(ss),cdSelection_(ss).rows.map(r=>r.values),
    currentIds,n,Date.now(),Math.random);
}
// Call ONLY from the already authenticated web-app handler.
// Returns at most one replacement; previous four cards should remain in the client.
function cultureDiscoveryDefer(ss, itemId, currentIds) {
  if (!Array.isArray(currentIds) || typeof itemId !== "string" || !itemId)
    throw Error("Invalid defer request");
  const lock=LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    const catalog=cdCatalog_(ss);
    const item=catalog.find(x=>x.id===itemId);
    if (!item) throw Error("Unknown catalog item");
    if (cdHistory_(ss).some(v=>cdMatches_(item,{title:v.Titel})))
      throw Error("Already in history");
    const selection=cdSelection_(ss);
    const matches=selection.rows.filter(r=>cdSeries_(r.values.Typ)&&cdMatches_(item,cdIdentity_(r.values)));
    if (matches.some(r=>cdNorm_(r.values.Status)!=="zuruckgestellt" && cdText_(r.values.Status)))
      throw Error("Already permanently excluded or on watchlist");
    const now=new Date();
    const until=new Date(now.getTime()+30*24*60*60*1000);
    const row=matches.length ? matches[0].row : selection.sheet.getLastRow()+1;
    const values=[item.id,item.title,"Serie","Zurückgestellt",JSON.stringify(item),now,until];
    // Fail if existing column order changed; don't overwrite unrelated fields.
    if (selection.indexes.some((x,i)=>x!==i)) throw Error("Unexpected selection schema");
    if(row>selection.sheet.getMaxRows())selection.sheet.insertRowsAfter(selection.sheet.getMaxRows(),1);
    selection.sheet.getRange(row,1,1,7).setValues([values]);
    selection.sheet.getRange(row,7).setNumberFormat("dd.mm.yyyy hh:mm");
    SpreadsheetApp.flush();
    const replacement=cultureDiscoveryRefresh(ss,[...currentIds,itemId],1);
    return {deferredUntil:until.toISOString(),replacement:replacement[0]||null};
  } finally { lock.releaseLock(); }
}

// Run manually in Apps Script editor to test pure selection logic (no sheet writes).
function cultureDiscoverySelfTest() {
  
  const assert=(ok,msg)=>{if(!ok)throw Error(msg)};
  const catalog=Array.from({length:10},(_,i)=>({id:"tt"+i,imdbID:"tt"+i,title:"Title "+i}));
  const h=[{Titel:"Title 0",Bewertung:0}];
  const sel=[{ID:"tt1",Titel:"Title 1",Typ:"Serie",Status:"Watchlist"},{ID:"tt2",Titel:"Title 2",Typ:"Serie",Status:"Zurückgestellt","Gesperrt bis":"2027-01-01T00:00:00Z"},{ID:"tt3",Titel:"Title 3",Typ:"Serie",Status:"Zurückgestellt","Gesperrt bis":"2026-01-01T00:00:00Z"}];
  const now=Date.parse("2026-12-01T00:00:00Z");
  const picked=cdPick_(catalog,h,sel,["tt4"],5,now,()=>0);
  assert(picked.length===5 && new Set(picked.map(x=>x.id)).size===5,"unique");
  assert(!picked.some(x=>["tt0","tt1","tt2","tt4"].includes(x.id)),"exclusions");
  assert(picked.some(x=>x.id==="tt3"),"expired cooldown");
  assert(cdPick_(catalog.slice(0,2),h,sel,[],5,now,()=>0).length===0,"exhaustion");
  assert(cdNorm_("True Detectives")==="truedetective","legacy typo");
  
  return "OK";
}
