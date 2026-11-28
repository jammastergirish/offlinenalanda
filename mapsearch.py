"""Offline place search for OfflineNalanda's maps.

Map files hold named things: countries, cities, neighbourhoods, shops, parks, streets, rivers.
This module reads every tile of the downloaded map files once, pulls out each named thing
with its location, and stores them in a small search index (maps/places.db).
It can't find house-number addresses, because the map data doesn't include them.
"""

from __future__ import annotations

import gzip
import math
import re
import sqlite3
from pathlib import Path

# ---------------------------------------------------------------- reading vector tiles
# Map tiles use the Mapbox Vector Tile format, which is Protocol Buffers. We only need
# names, a few properties and one point per feature, so a small decoder is enough.


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes):
    """Yield (field number, wire type, value) for each field in a protobuf message."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            val = buf[i : i + length]
            i += length
        elif wire == 1:
            val = buf[i : i + 8]
            i += 8
        elif wire == 5:
            val = buf[i : i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield field, wire, val


def _packed(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


def _value(buf: bytes):
    import struct

    for field, wire, val in _fields(buf):
        if field == 1:
            return val.decode("utf-8", "replace")
        if field == 2:
            return struct.unpack("<f", val)[0]
        if field == 3:
            return struct.unpack("<d", val)[0]
        if field in (4, 5):
            return val
        if field == 6:
            return (val >> 1) ^ -(val & 1)
        if field == 7:
            return bool(val)
    return None


def _first_point(geom: list[int]) -> tuple[int, int]:
    """The first vertex of a feature's geometry, in tile units."""
    if len(geom) < 3:
        return 0, 0
    zz = lambda v: (v >> 1) ^ -(v & 1)
    return zz(geom[1]), zz(geom[2])


def decode(tile: bytes) -> dict[str, list]:
    """{layer name: [(properties, (x, y) as a fraction of the tile, geometry type), ...]}"""
    layers = {}
    for field, _, layer_buf in _fields(tile):
        if field != 3:
            continue
        name, keys, values, feats, extent = "", [], [], [], 4096
        for f, _, v in _fields(layer_buf):
            if f == 1:
                name = v.decode()
            elif f == 2:
                feats.append(v)
            elif f == 3:
                keys.append(v.decode())
            elif f == 4:
                values.append(_value(v))
            elif f == 5:
                extent = v
        out = []
        for fb in feats:
            tags, geom, gtype = [], [], 0
            for f, wire, v in _fields(fb):
                if f == 2:
                    tags = _packed(v)
                elif f == 3:
                    gtype = v
                elif f == 4:
                    geom = _packed(v)
            props = {
                keys[tags[k]]: values[tags[k + 1]] for k in range(0, len(tags) - 1, 2)
            }
            x, y = _first_point(geom)
            out.append((props, (x / extent, y / extent), gtype))
        layers[name] = out
    return layers


def to_lonlat(z: int, x: int, y: int, u: float, v: float) -> tuple[float, float]:
    n = 2**z
    lon = (x + u) / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + v) / n))))
    return lon, lat


# ---------------------------------------------------------------- building the index

SCHEMA = """
CREATE TABLE IF NOT EXISTS places (id INTEGER PRIMARY KEY, name TEXT, kind TEXT, layer TEXT,
  lon REAL, lat REAL, rank INTEGER, cell TEXT, extra TEXT, UNIQUE(name, kind, cell));
CREATE VIRTUAL TABLE IF NOT EXISTS places_fts USING fts5(name, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 2');
CREATE INDEX IF NOT EXISTS places_geo ON places(lat, lon);
"""
LAYERS = {
    "places",
    "pois",
    "roads",
    "water",
    "landuse",
    "natural",
    "transit",
    "landcover",
}
# Lower rank shows first. Big places beat small ones; shops beat streets.
PLACE_RANK = {
    "country": 0,
    "region": 1,
    "locality": 2,
    "macrohood": 3,
    "neighbourhood": 3,
    "microhood": 4,
}


STOPS = {"stop", "bus_stop", "tram_stop", "platform", "stop_position", "station_entrance", "subway_entrance", "bus_station"}


def _rank(layer: str, props: dict) -> int:
    kind = str(props.get("kind", ""))
    if layer == "places":
        pop = props.get("population_rank")
        base = PLACE_RANK.get(kind, 4)
        return base * 10 + (
            10 - int(pop) if isinstance(pop, (int, float)) and pop <= 10 else 5
        )
    if layer == "pois" and kind in STOPS:
        return 90  # stops come after the streets they're named after
    if layer == "pois":
        # The map shows important places (airports, big parks) from further out: a lower min_zoom.
        mz = props.get("min_zoom")
        return 50 + int(mz) if isinstance(mz, (int, float)) else 66
    if layer in ("water", "natural", "landuse", "landcover"):
        return 70
    if layer == "roads":
        return 80
    return 90  # transit stops come after the streets they're named after


# Abbreviations in address data, spelled out so "Street" and "St" both find them. Street types are
# only expanded at the end ("ST JAMES ST" is St James Street) and directions only at the start.
STREET_TYPES = {
    "st": "Street", "ave": "Avenue", "av": "Avenue", "blvd": "Boulevard", "dr": "Drive", "rd": "Road",
    "ln": "Lane", "ct": "Court", "pl": "Place", "ter": "Terrace", "hwy": "Highway", "pkwy": "Parkway",
    "cir": "Circle", "sq": "Square", "aly": "Alley", "trl": "Trail", "plz": "Plaza",
}
DIRECTIONS = {"n": "North", "s": "South", "e": "East", "w": "West"}


def pretty_street(street: str) -> str:
    """'GOUGH ST' -> 'Gough Street', 'W 4TH ST' -> 'West 4th Street'. Leaves mixed-case names alone."""
    if street != street.upper():
        return street
    words = [w.lower() if w[:1].isdigit() else w.capitalize() for w in street.split()]
    if len(words) > 1 and words[-1].lower() in STREET_TYPES:
        words[-1] = STREET_TYPES[words[-1].lower()]
    if len(words) > 2 and words[0].lower() in DIRECTIONS:
        words[0] = DIRECTIONS[words[0].lower()]
    return " ".join(words)


def compact_addresses(src: Path, dest: Path) -> int:
    """Rewrite Overture's address download (about 550 bytes a record) keeping only number, street,
    postcode, city and position (about 90 bytes). Returns how many records were kept."""
    import json

    kept = 0
    tmp = dest.with_suffix(".tmp")
    with open(src, encoding="utf-8") as fin, open(tmp, "w", encoding="utf-8") as fout:
        for line in fin:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            try:
                f = json.loads(line)
                p = f["properties"]
                lon, lat = f["geometry"]["coordinates"][:2]
            except Exception:
                continue
            if not p.get("number") or not p.get("street"):
                continue
            levels = [lvl.get("value") for lvl in (p.get("address_levels") or []) if lvl.get("value")]
            fout.write(json.dumps({"n": p["number"], "s": p["street"], "p": p.get("postcode") or "",
                                   "c": p.get("postal_city") or (levels[-1] if levels else ""),
                                   "x": round(lon, 6), "y": round(lat, 6)}, ensure_ascii=False) + "\n")
            kept += 1
    tmp.replace(dest)
    return kept


def add_addresses(c: sqlite3.Connection, path: Path) -> None:
    """Add Overture address records (one JSON object per line) to the index, one per street address."""
    import json

    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            try:
                r = json.loads(line)
                number, street = str(r["n"]).strip(), str(r["s"]).strip()
                lon, lat, postcode, city = float(r["x"]), float(r["y"]), r.get("p") or "", r.get("c") or ""
            except Exception:
                continue
            if not number or not street:
                continue
            name = f"{number} {pretty_street(street)}"
            extra = " ".join(x for x in (city, postcode) if x)
            # Apartment units share one entry: same number, street and postcode.
            cell = f"{postcode}:{round(lon, 3)}:{round(lat, 3)}"
            cur = c.execute("INSERT OR IGNORE INTO places (name, kind, layer, lon, lat, rank, cell, extra) "
                            "VALUES (?,?,?,?,?,?,?,?)", (name, "address", "addresses", lon, lat, 85, cell, extra))
            if cur.rowcount:
                # Index the abbreviated form too, so "1530 gough st" finds "1530 Gough Street".
                c.execute("INSERT INTO places_fts (rowid, name) VALUES (?, ?)",
                          (cur.lastrowid, f"{name} {number} {street} {extra}"))


def build_addresses(paths: list[Path], db: Path) -> int:
    """Index street addresses on their own, so adding an area doesn't mean re-reading every map tile."""
    tmp = db.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    c = sqlite3.connect(tmp)
    c.executescript(SCHEMA)
    for path in paths:
        if path.exists():
            add_addresses(c, path)
    c.commit()
    count = c.execute("SELECT count(*) FROM places").fetchone()[0]
    c.close()
    tmp.replace(db)
    return count


def build_index(files: list[tuple[Path, int | None, set[str]]], db: Path, progress=None) -> int:
    """Index named features. Each entry is (map file, which zoom to read or None for every zoom,
    which layers). Returns the number of places stored."""
    from pmtiles.reader import MmapSource, Reader, all_tiles

    tmp = db.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    c = sqlite3.connect(tmp)
    c.executescript(SCHEMA)
    for path, zoom, layers in files:
        if not path.exists():
            continue
        with open(path, "rb") as fh:
            src = MmapSource(fh)
            header = Reader(src).header()
            gz = header.get("tile_compression") in (2, "gzip") or str(
                header.get("tile_compression")
            ).endswith("GZIP")
            done = 0
            for (z, x, y), data in all_tiles(src):
                if zoom is not None and z > zoom:
                    break  # tiles are stored in zoom order, so nothing further is needed
                if zoom is not None and z != zoom:
                    continue
                if gz or data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                for layer, feats in decode(data).items():
                    if layer not in layers:
                        continue
                    for props, (u, v), _ in feats:
                        name = props.get("name:en") or props.get("name")
                        if not isinstance(name, str) or not name.strip():
                            continue
                        lon, lat = to_lonlat(z, x, y, u, v)
                        kind = str(props.get("kind") or layer)
                        # One entry per name and kind per ~2 km square, so a long street isn't listed 50 times.
                        cell = f"{round(lon * 50)}:{round(lat * 50)}"
                        cur = c.execute(
                            "INSERT OR IGNORE INTO places (name, kind, layer, lon, lat, rank, cell) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (
                                name.strip(),
                                kind,
                                layer,
                                lon,
                                lat,
                                _rank(layer, props),
                                cell,
                            ),
                        )
                        if cur.rowcount:
                            c.execute(
                                "INSERT INTO places_fts (rowid, name) VALUES (?, ?)",
                                (cur.lastrowid, name),
                            )
                done += 1
                if done % 2000 == 0:
                    c.commit()
                    if progress:
                        progress(path.name, done)
    c.commit()
    count = c.execute("SELECT count(*) FROM places").fetchone()[0]
    c.close()
    tmp.replace(db)
    return count


# ---------------------------------------------------------------- searching

BIG_LAYERS = {"water", "natural", "landuse", "landcover"}
BIG_KINDS = {"park", "nature_reserve", "national_park", "aerodrome", "university", "college", "zoo",
             "golf_course", "cemetery", "forest", "stadium", "protected_area", "garden"}

KIND_LABEL = {
    "address": "Address",
    "aerodrome": "Airport",
    "country": "Country",
    "region": "Region",
    "locality": "Town or city",
    "macrohood": "District",
    "neighbourhood": "Neighbourhood",
    "microhood": "Neighbourhood",
}


def label(layer: str, kind: str) -> str:
    if kind in KIND_LABEL:
        return KIND_LABEL[kind]
    if layer == "roads":
        return "Street"
    return kind.replace("_", " ").capitalize()


def search(
    db: Path,
    q: str,
    lon: float | None = None,
    lat: float | None = None,
    limit: int = 12,
    addresses_db: Path | None = None,
) -> list[dict]:
    words = re.findall(r"\w+", q, flags=re.UNICODE)
    has_addresses = addresses_db is not None and addresses_db.exists()
    if not words or not (db.exists() or has_addresses):
        return []
    fts = " ".join(f'"{w}"' for w in words[:-1]) + f' "{words[-1]}"*'
    c = sqlite3.connect(db if db.exists() else ":memory:")
    c.row_factory = sqlite3.Row
    if not db.exists():
        c.executescript(SCHEMA)  # only addresses so far: search an empty map index alongside them
    rows = c.execute(
        "SELECT * FROM places WHERE id IN (SELECT rowid FROM places_fts WHERE places_fts MATCH ? "
        "LIMIT 3000)",
        (fts,),
    ).fetchall()
    if has_addresses:
        c.execute("ATTACH DATABASE ? AS a", (str(addresses_db),))
        rows += c.execute("SELECT * FROM a.places WHERE id IN (SELECT rowid FROM a.places_fts(?) LIMIT 3000)",
                          (fts,)).fetchall()
    ql = q.strip().lower()

    # "cafe", "airports", "hospital": list the nearest places of that kind, like a map app does.
    want = ql[:-1] if ql.endswith("s") and len(ql) > 3 else ql
    kinds = [k for (k, layer) in c.execute("SELECT DISTINCT kind, layer FROM places WHERE layer='pois'")
             if want in (k.replace("_", " "), label(layer, k).lower())]
    category = bool(kinds) and lon is not None
    if category:
        box = 1.5  # degrees around where you're looking
        rows = c.execute(
            f"SELECT * FROM places WHERE kind IN ({','.join('?' * len(kinds))}) AND layer='pois' "
            "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (*kinds, lat - box, lat + box, lon - box, lon + box),
        ).fetchall() or rows

    def score(r):
        name = r["name"].lower()
        if category and r["kind"] in kinds:
            exact = 0
        else:
            exact = 0 if name == ql else 1 if name.startswith(ql) else 2
        dist = 0.0
        if lon is not None and lat is not None:
            dist = math.hypot(
                (r["lon"] - lon) * math.cos(math.radians(lat)), r["lat"] - lat
            )
        # Exact names first, then important things, then whatever is closest to where you're looking.
        if category:
            return (exact, dist)
        bucket = r["rank"] // 10
        # Towns and countries you name exactly come first; after that, things near where you're looking.
        place = 0 if (exact == 0 and bucket <= 2) else 1 if dist < 0.3 else 2
        return (exact, place, bucket, dist)

    out, seen = [], []
    for r in sorted(rows, key=score):
        if any(
            r["name"] == s["name"]
            and (r["kind"] == s["kind"] or r["layer"] == s["layer"] == "roads")
            # Towns are labelled at slightly different spots at each zoom, so allow more room for them.
            and abs(r["lon"] - s["lon"]) < {"places": 0.5, "roads": 0.15}.get(r["layer"], 0.05)
            and abs(r["lat"] - s["lat"]) < {"places": 0.5, "roads": 0.15}.get(r["layer"], 0.05)
            for s in seen
        ):
            continue  # the same street or chain shop next door
        seen.append(r)
        near = None
        if r["layer"] == "places":
            # Say which region or country a town is in, e.g. San Francisco, California vs. San Francisco, Córdoba.
            n = c.execute("SELECT name FROM places WHERE layer='places' AND kind IN ('region','country') "
                          "AND name != ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                          "ORDER BY kind='country', ((lat-?)*(lat-?) + (lon-?)*(lon-?)) LIMIT 1",
                          (r["name"], r["lat"] - 6, r["lat"] + 6, r["lon"] - 6, r["lon"] + 6,
                           r["lat"], r["lat"], r["lon"], r["lon"])).fetchone()
            near = n["name"] if n else None
        if r["layer"] == "addresses":
            near = r["extra"] or None  # its city and postcode
        elif not (r["layer"] == "places" and r["rank"] < 30):
            n = c.execute(
                "SELECT name FROM places WHERE layer='places' AND kind IN ('locality','neighbourhood','macrohood') "
                "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? ORDER BY "
                "((lat-?)*(lat-?) + (lon-?)*(lon-?)) LIMIT 1",
                (
                    r["lat"] - 0.3,
                    r["lat"] + 0.3,
                    r["lon"] - 0.3,
                    r["lon"] + 0.3,
                    r["lat"],
                    r["lat"],
                    r["lon"],
                    r["lon"],
                ),
            ).fetchone()
            near = n["name"] if n and n["name"] != r["name"] else None
        out.append(
            {
                "name": r["name"],
                "type": label(r["layer"], r["kind"]),
                "near": near,
                "lon": r["lon"],
                "lat": r["lat"],
                "zoom": {0: 4, 1: 6, 2: 11}.get(r["rank"] // 10, 14)
                if r["layer"] == "places"
                else 14 if r["layer"] in BIG_LAYERS or r["kind"] in BIG_KINDS
                else 16 if r["layer"] == "roads"
                else 18 if r["layer"] == "addresses"
                else 17,
            }
        )
        if len(out) >= limit:
            break
    c.close()
    return out
