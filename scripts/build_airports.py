#!/usr/bin/env python3
"""Regenerate the `city` column of airports.json with the place the airport serves.

The upstream list (AWeirdDev/flights `enums/airports.csv`) carries the airport's
ward/village in its city column: IST=Bahcelievler, ECN=Geri, LHR=West Drayton,
JFK=Inwood, ADB="IZM", AAA="AAA". That is misleading for an agent deciding what
a code means, so the city is re-derived from:

  1. OVERRIDES below — reviewed by hand, for cases both sources get wrong;
  2. Wikidata P931 (place served), taken only when a candidate is typed as a
     settlement (city/town/village/municipality/commune/...): IST=Istanbul,
     ADB=İzmir, JFK=New York City, LHR=London;
  3. OurAirports `municipality` (public domain), normalized: TPE=Taoyuan,
     BRU=Brussels, KIX=Osaka;
  4. the airport name, when the remaining candidate is just the code;
  5. the existing value — always reported as an upstream fallback.

Everything else in the record (name, state, ISO country) is left untouched, so
the output shape never changes. The script needs the network (Wikidata SPARQL +
OurAirports CSV) but the committed JSON does not: the runner stays offline.

Usage:
  python3 scripts/build_airports.py                  # regenerate in place
  python3 scripts/build_airports.py --check          # verify, write nothing
  python3 scripts/build_airports.py --no-wikidata    # OurAirports only
  python3 scripts/build_airports.py --ourairports airports.csv
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AIRPORTS_JSON = ROOT / "airports.json"

OURAIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
WIKIDATA_URL = "https://query.wikidata.org/sparql"
USER_AGENT = "find-flight-build/0.3 (+https://github.com/fcan-dev/find-flight)"
BATCH = 250

# A P931 value counts as "a place people live in" when one of its Wikidata
# types is a settlement: city, town, village, municipality, commune, ... This
# is matched on the English type label (e.g. "port city", "metropolitan
# municipality in Turkey", "commune of French Polynesia") so it keeps working
# for country-specific type items, and it excludes regions, districts and
# countries ("metropolitan area" does not match "metropolis").
SETTLEMENT_TYPE_RE = re.compile(
    r"\b(city|town|village|municipality|municipalities|commune|settlement|"
    r"settlements|metropolis|megacity|capital)\b",
    re.IGNORECASE,
)

# Some rows point at an entity instead of a name ("Q1822"); never show that.
QID_RE = re.compile(r"^Q\d+$")

# Airports whose name is not a place either; used only as a last resort.
NOT_A_PLACE_RE = re.compile(
    r"(airport|airfield|airstrip|air\s?base|air\s?station|heliport|seaplane|"
    r"runway|air\s?force|military|air\s?terminal)",
    re.IGNORECASE,
)

# Reviewed by hand: both sources resolve these to a region or a ward.
OVERRIDES = {
    "ECN": "Nicosia",  # Ercan airport serves Nicosia; OurAirports says "Tymbou"
}

OURAIRPORTS_RANK = {
    "large_airport": 0,
    "medium_airport": 1,
    "small_airport": 2,
    "heliport": 3,
    "seaplane_base": 4,
}


def normalize_city(text: str) -> str:
    """'Pendik, Istanbul' -> 'Istanbul'; 'Tymbou (Kirklar)' -> 'Tymbou'."""
    text = " ".join((text or "").split())
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    if "," in text:
        text = text.split(",")[-1].strip()
    if not text or QID_RE.match(text):
        return ""
    return text


def city_from_name(name: str) -> str:
    """Last resort for rows whose city is only the code: 'Abau' -> 'Abau'."""
    text = re.sub(
        r"\s+(international\s+)?(airport|airfield|airstrip|air\s?base|"
        r"air\s?station|heliport|seaplane\s?base|runway).*$",
        "", name or "", flags=re.IGNORECASE,
    ).strip(" -,.")
    if not text or NOT_A_PLACE_RE.search(text) or QID_RE.match(text):
        return ""
    return text


def fetch(url: str, timeout: int = 75) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def sparql(query: str, what: str) -> dict:
    """Run a SPARQL query; abort (never half-write) if it keeps failing."""
    url = f"{WIKIDATA_URL}?format=json&query={urllib.parse.quote(query)}"
    for attempt in range(3):
        try:
            return json.loads(fetch(url))
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                raise RuntimeError(f"{what} failed: {exc}") from exc
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def load_ourairports(path: str | None) -> dict[str, str]:
    """IATA code -> municipality, preferring the larger airport per code."""
    raw = Path(path).read_bytes() if path else fetch(OURAIRPORTS_URL)
    best: dict[str, tuple[int, str]] = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8"))):
        code = (row.get("iata_code") or "").strip().upper()
        if len(code) != 3:
            continue
        rank = OURAIRPORTS_RANK.get(row.get("type") or "", 9)
        if code not in best or rank < best[code][0]:
            best[code] = (rank, row.get("municipality") or "")
    return {code: city for code, (_, city) in best.items()}


def wikidata_served(codes: list[str]) -> dict[str, dict[str, set[str]]]:
    """code -> {P931 entity QID: {P31 type QIDs}} — no labels yet."""
    out: dict[str, dict[str, set[str]]] = {}
    for start in range(0, len(codes), BATCH):
        chunk = codes[start:start + BATCH]
        query = """
SELECT ?iata ?served (GROUP_CONCAT(DISTINCT ?type; separator=" ") AS ?types) WHERE {
  VALUES ?iata { %s }
  ?airport wdt:P238 ?iata .
  ?airport wdt:P931 ?served .
  OPTIONAL { ?served wdt:P31 ?type . }
}
GROUP BY ?iata ?served
""" % " ".join(f'"{c}"' for c in chunk)
        payload = sparql(query, f"wikidata place-served batch at {start}")
        for binding in payload["results"]["bindings"]:
            code = binding["iata"]["value"].upper()
            qid = binding["served"]["value"].rsplit("/", 1)[-1]
            types = {t.rsplit("/", 1)[-1]
                     for t in (binding.get("types", {}).get("value") or "").split()}
            out.setdefault(code, {})[qid] = types
        print(f"  {min(start + BATCH, len(codes))}/{len(codes)} codes queried")
    return out


def wikidata_labels(qids: set[str]) -> dict[str, str]:
    """Resolve entity QIDs to labels, preferring English over the multilingual."""
    found: dict[str, str] = {}
    ordered = sorted(qids)
    for start in range(0, len(ordered), BATCH):
        chunk = ordered[start:start + BATCH]
        query = """
SELECT ?entity ?label WHERE {
  VALUES ?entity { %s }
  ?entity rdfs:label ?label . FILTER(LANG(?label) IN ("en", "mul"))
}
""" % " ".join(f"wd:{q}" for q in chunk)
        payload = sparql(query, f"wikidata label batch at {start}")
        for binding in payload["results"]["bindings"]:
            qid = binding["entity"]["value"].rsplit("/", 1)[-1]
            label = binding["label"]["value"]
            if not label or QID_RE.match(label):
                continue
            if binding["label"].get("xml:lang") == "en" or qid not in found:
                found[qid] = label
    return found


def build_city_map(
    airports: dict[str, list[str]],
    ourairports: dict[str, str],
    served: dict[str, dict[str, set[str]]],
    labels: dict[str, str],
) -> dict[str, tuple[str, str]]:
    """code -> (city, source). Deterministic: same inputs, same output."""
    result: dict[str, tuple[str, str]] = {}
    for code, record in airports.items():
        name, upstream_city = record[0], record[1]

        if code in OVERRIDES:
            result[code] = (OVERRIDES[code], "override")
            continue

        settlements = sorted(
            labels[qid]
            for qid, types in (served.get(code) or {}).items()
            if qid in labels
            and any(SETTLEMENT_TYPE_RE.search(labels.get(t, "")) for t in types)
        )
        if settlements:
            result[code] = (settlements[0], "wikidata")
            continue

        city = normalize_city(ourairports.get(code, ""))
        if city:
            result[code] = (city, "ourairports")
            continue

        if upstream_city == code and city_from_name(name):
            result[code] = (city_from_name(name), "airport-name")
            continue

        result[code] = (upstream_city, "upstream")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="compare airports.json with a rebuild; write nothing")
    parser.add_argument("--no-wikidata", action="store_true",
                        help="skip Wikidata; use overrides + OurAirports only")
    parser.add_argument("--ourairports", metavar="PATH",
                        help="local airports.csv instead of downloading it")
    args = parser.parse_args(argv)

    table = json.loads(AIRPORTS_JSON.read_text(encoding="utf-8"))
    codes = sorted(table)
    print(f"{len(codes)} airport codes in {AIRPORTS_JSON.name}")

    print("loading OurAirports municipalities...")
    ourairports = load_ourairports(args.ourairports)
    print(f"  {len(ourairports)} codes with a municipality row")

    served: dict[str, dict[str, set[str]]] = {}
    labels: dict[str, str] = {}
    if args.no_wikidata:
        print("skipping Wikidata (--no-wikidata)")
    else:
        print(f"querying Wikidata P931 in batches of {BATCH}...")
        served = wikidata_served(codes)
        qids = {q for cands in served.values() for q in cands}
        qids |= {t for cands in served.values() for types in cands.values()
                 for t in types}
        print(f"  {len(served)} codes carry a place-served value; "
              f"resolving {len(qids)} labels...")
        labels = wikidata_labels(qids)
        print(f"  {len(labels)} labels resolved")

    city_map = build_city_map(table, ourairports, served, labels)

    counts: dict[str, int] = {}
    changed = 0
    for code, (city, source) in city_map.items():
        counts[source] = counts.get(source, 0) + 1
        if city != table[code][1]:
            changed += 1
    print("sources: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"cities changed: {changed}")

    fallbacks = [c for c, (_, src) in city_map.items() if src == "upstream"]
    if fallbacks:
        print(f"kept the upstream value for {len(fallbacks)} codes "
              f"(first 10: {', '.join(fallbacks[:10])})")

    rebuilt = {code: [rec[0], city_map[code][0], rec[2], rec[3]]
               for code, rec in table.items()}

    if args.check:
        if rebuilt == table:
            print("airports.json is up to date")
            return 0
        stale = [c for c in codes if rebuilt[c] != table[c]]
        print(f"airports.json is stale ({len(stale)} codes differ; "
              f"first 10: {', '.join(stale[:10])})", file=sys.stderr)
        return 1

    AIRPORTS_JSON.write_text(
        json.dumps(rebuilt, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"wrote {AIRPORTS_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
