"""Decoding map tiles and ranking place-search results."""

import sqlite3

import mapsearch as m


def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(num, wire, payload):
    key = varint((num << 3) | wire)
    if wire == 0:
        return key + varint(payload)
    return key + varint(len(payload)) + payload


def make_tile(layer, props, x, y, extent=4096):
    """A one-feature vector tile, built the way Protomaps builds them."""
    keys, values, tags = [], [], []
    for k, v in props.items():
        keys.append(k)
        values.append(field(1, 2, v.encode()))
        tags += [len(keys) - 1, len(values) - 1]
    zz = lambda v: (v << 1) ^ (v >> 31)
    geom = b"".join(varint(c) for c in (9, zz(x), zz(y)))  # MoveTo(1), x, y
    feature = (
        field(2, 2, b"".join(varint(t) for t in tags))
        + field(3, 0, 1)
        + field(4, 2, geom)
    )
    body = field(1, 2, layer.encode()) + field(2, 2, feature)
    body += b"".join(field(3, 2, k.encode()) for k in keys) + b"".join(
        field(4, 2, v) for v in values
    )
    body += field(5, 0, extent)
    return field(3, 2, body)


def test_decode_reads_names_and_position():
    tile = make_tile("places", {"name": "Testville", "kind": "locality"}, 1024, 3072)
    layers = m.decode(tile)
    ((props, (u, v), gtype),) = layers["places"]
    assert props == {"name": "Testville", "kind": "locality"}
    assert (u, v) == (0.25, 0.75)
    assert gtype == 1


def test_tile_coordinates_to_lon_lat():
    lon, lat = m.to_lonlat(0, 0, 0, 0.5, 0.5)
    assert abs(lon) < 1e-9 and abs(lat) < 1e-9
    lon, lat = m.to_lonlat(1, 0, 0, 0, 0)
    assert lon == -180 and lat > 85


def make_db(tmp_path, rows):
    db = tmp_path / "places.db"
    c = sqlite3.connect(db)
    c.executescript(m.SCHEMA)
    for i, (name, kind, layer, lon, lat, rank) in enumerate(rows):
        c.execute(
            "INSERT INTO places (name, kind, layer, lon, lat, rank, cell) VALUES (?,?,?,?,?,?,?)",
            (name, kind, layer, lon, lat, rank, str(i)),
        )
        c.execute(
            "INSERT INTO places_fts (rowid, name) VALUES (last_insert_rowid(), ?)",
            (name,),
        )
    c.commit()
    c.close()
    return db


def test_search_prefers_exact_towns_then_nearby_things(tmp_path):
    db = make_db(
        tmp_path,
        [
            ("Paris", "locality", "places", 2.35, 48.85, 20),
            ("Paris Pizza", "restaurant", "pois", -122.41, 37.79, 66),
            ("Île-de-France", "region", "places", 2.5, 48.7, 15),
            ("California", "region", "places", -119.4, 36.8, 15),
        ],
    )
    names = [r["name"] for r in m.search(db, "paris", -122.42, 37.77)]
    assert names[:2] == ["Paris", "Paris Pizza"]
    assert m.search(db, "paris", -122.42, 37.77)[0]["near"] == "Île-de-France"


def test_search_by_kind_lists_the_nearest(tmp_path):
    db = make_db(
        tmp_path,
        [
            ("Far Cafe", "cafe", "pois", -122.30, 37.77, 66),
            ("Near Cafe", "cafe", "pois", -122.42, 37.77, 66),
            ("Cafe Street", "minor_road", "roads", -122.42, 37.77, 80),
        ],
    )
    names = [r["name"] for r in m.search(db, "cafes", -122.42, 37.77)]
    assert names[:2] == ["Near Cafe", "Far Cafe"]


def test_streets_come_before_stops_named_after_them(tmp_path):
    db = make_db(
        tmp_path,
        [
            ("Market Street & 5th Street", "bus_stop", "pois", -122.407, 37.784, 90),
            ("Market Street", "major_road", "roads", -122.41, 37.78, 80),
            (
                "Market Street",
                "minor_road",
                "roads",
                -122.42,
                37.775,
                80,
            ),  # another stretch of the same street
        ],
    )
    results = m.search(db, "market st", -122.41, 37.78)
    assert [r["type"] for r in results] == ["Street", "Bus stop"]


def test_search_ignores_punctuation_and_missing_index(tmp_path):
    db = make_db(tmp_path, [('Café "Odd" Name', "cafe", "pois", 0, 0, 66)])
    assert m.search(db, '"odd', 0, 0)  # a stray quote still finds it
    assert m.search(db, 'odd" OR name', 0, 0) == []  # every word must match; OR is just a word, not an error
    assert m.search(tmp_path / "nope.db", "anything") == []


def test_street_names_are_spelled_out_carefully():
    assert m.pretty_street("GOUGH ST") == "Gough Street"
    assert m.pretty_street("ST JAMES ST") == "St James Street"  # only the last word is a street type
    assert m.pretty_street("W 4TH ST") == "West 4th Street"
    assert m.pretty_street("N ST") == "N Street"  # a street called N, not "North"
    assert m.pretty_street("Rue de Rivoli") == "Rue de Rivoli"  # already nicely written: left alone


def test_addresses_are_compacted_indexed_and_found(tmp_path):
    import json

    def rec(number, street, unit, lon, lat):
        return json.dumps({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
                           "properties": {"number": number, "street": street, "unit": unit, "postcode": "94109",
                                          "address_levels": [{"value": "CA"}, {"value": "San Francisco"}],
                                          "sources": [{"dataset": "x" * 300}]}})

    raw = tmp_path / "raw.jsonl"
    raw.write_text("\n".join([rec("1530", "GOUGH ST", "101", -122.425, 37.7879),
                              rec("1530", "GOUGH ST", "305", -122.425, 37.7879),  # same building, another flat
                              rec("12", "ST JAMES ST", None, -122.41, 37.78),
                              json.dumps({"properties": {"street": "NO NUMBER ST"}, "geometry": {"coordinates": [0, 0]}})]))
    small = tmp_path / "area.jsonl"
    assert m.compact_addresses(raw, small) == 3
    assert small.stat().st_size < raw.stat().st_size / 3

    addresses = tmp_path / "addresses.db"
    assert m.build_addresses([small], addresses) == 2  # two flats in one building count once
    no_map_index = tmp_path / "places.db"  # addresses work even before the map index exists
    for query in ("1530 gough", "1530 gough st", "1530 Gough Street", "1530 Gough St, San Francisco"):
        results = m.search(no_map_index, query, -122.42, 37.78, addresses_db=addresses)
        assert [(r["name"], r["type"], r["near"]) for r in results] == [
            ("1530 Gough Street", "Address", "San Francisco 94109")]
    assert m.search(no_map_index, "12 st james", -122.42, 37.78, addresses_db=addresses)[0]["name"] == "12 St James Street"


def test_map_places_and_addresses_are_searched_together(tmp_path):
    import json

    places = make_db(tmp_path, [("Page Street", "minor_road", "roads", -122.43, 37.772, 80)])
    raw = tmp_path / "raw.jsonl"
    raw.write_text(json.dumps({"type": "Feature", "geometry": {"type": "Point", "coordinates": [-122.433, 37.772]},
                               "properties": {"number": "1080", "street": "PAGE ST", "postcode": "94117",
                                              "address_levels": [{"value": "CA"}, {"value": "San Francisco"}]}}))
    small = tmp_path / "a.jsonl"
    m.compact_addresses(raw, small)
    addresses = tmp_path / "addresses.db"
    m.build_addresses([small], addresses)
    names = [r["name"] for r in m.search(places, "page st", -122.43, 37.77, addresses_db=addresses)]
    assert names == ["Page Street", "1080 Page Street"]
