"""Regenerate site/vendor/: world map geometry and the ISO 3166 code crosswalk.

    python tools/vendor_geo.py

Sources (pinned, hashed in site/vendor/manifest.json):
  * world-atlas 2.0.2 (Natural Earth 1:110m admin-0 countries, public domain; package ISC)
  * i18n-iso-countries 7.14.0 (ISO 3166-1 alpha-2 / alpha-3 / numeric table and English names; MIT)

Output keeps Natural Earth's shapes, rounded to 0.01°, keyed by ISO alpha-3. Each country also
gets an anchor point (area centroid of its largest polygon) for drawing bubbles and flow lines.
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from undercurrent.http import fetch  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "site" / "vendor"
PACKAGES = {
    "world-atlas": ("2.0.2", "https://registry.npmjs.org/world-atlas/-/world-atlas-2.0.2.tgz"),
    "i18n-iso-countries": ("7.14.0", "https://registry.npmjs.org/i18n-iso-countries/-/i18n-iso-countries-7.14.0.tgz"),
}


def _member(tgz: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as tf:
        return tf.extractfile(f"package/{name}").read()


def decode_topology(topo: dict, obj: str) -> list[dict]:
    """TopoJSON -> list of {id, name, polygons: [[ring, ...], ...]} in lon/lat."""
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for dx, dy in arc:
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        arcs.append(pts)

    def ring(idx: list[int]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for i in idx:
            pts = arcs[i] if i >= 0 else arcs[~i][::-1]
            out.extend(pts if not out else pts[1:])
        return out

    feats = []
    for g in topo["objects"][obj]["geometries"]:
        if g["type"] == "Polygon":
            polys = [[ring(r) for r in g["arcs"]]]
        elif g["type"] == "MultiPolygon":
            polys = [[ring(r) for r in p] for p in g["arcs"]]
        else:
            continue
        feats.append({"id": g.get("id"), "name": g["properties"]["name"], "polygons": polys})
    return feats


def _clip(ring: list, x: float, keep_left: bool) -> list:
    """Sutherland–Hodgman clip of a ring against the vertical line lon = x."""
    inside = (lambda p: p[0] <= x) if keep_left else (lambda p: p[0] >= x)
    out = []
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if inside(b):
            if not inside(a):
                out.append((x, a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])))
            out.append(b)
        elif inside(a):
            out.append((x, a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0])))
    return out


def split_antimeridian(polygons: list) -> list:
    """Rings stored with a ±180° jump are unwrapped, clipped at ±180° and the overflow moved
    to the other side, so a flat projection draws them without a stripe across the map.
    Rings that do not close after unwrapping (the polar cap of Antarctica) are left as they are."""
    out = []
    for poly in polygons:
        outer = poly[0]
        un, off = [outer[0]], 0.0
        for x, y in outer[1:]:
            d = x + off - un[-1][0]
            off += -360 if d > 180 else 360 if d < -180 else 0
            un.append((x + off, y))
        if off != 0 or all(-180 <= x <= 180 for x, _ in un):
            out.append(poly)
            continue
        main = _clip(_clip(un, 180, True), -180, False)
        east = [(x - 360, y) for x, y in _clip(un, 180, False)]
        west = [(x + 360, y) for x, y in _clip(un, -180, True)]
        out += [[piece] for piece in (main, east, west) if len(piece) >= 3]
    return out


def _area_centroid(r: list[tuple[float, float]]) -> tuple[float, float, float]:
    a = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(r, r[1:] + r[:1]):
        c = x0 * y1 - x1 * y0
        a += c
        cx += (x0 + x1) * c
        cy += (y0 + y1) * c
    if abs(a) < 1e-12:
        xs, ys = zip(*r)
        return 0.0, sum(xs) / len(xs), sum(ys) / len(ys)
    return abs(a / 2), cx / (3 * a), cy / (3 * a)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = {}
    blobs = {}
    for name, (ver, url) in PACKAGES.items():
        body, rec = fetch(url)
        blobs[name] = body
        manifest[name] = {"version": ver, **rec.to_dict()}

    codes = json.loads(_member(blobs["i18n-iso-countries"], "codes.json"))
    en = json.loads(_member(blobs["i18n-iso-countries"], "langs/en.json"))["countries"]
    iso = {}
    for a2, a3, num, _ in codes:
        nm = en.get(a2)
        iso[a3] = {"a2": a2, "num": num, "name": nm[0] if isinstance(nm, list) else nm}

    topo = json.loads(_member(blobs["world-atlas"], "countries-110m.json"))
    by_num = {v["num"]: a3 for a3, v in iso.items()}
    world = {}
    unlinked = []
    for f in decode_topology(topo, "countries"):
        a3 = by_num.get(f["id"]) if f["id"] else None
        split = split_antimeridian(f["polygons"])
        polys = [[[[round(x, 2), round(y, 2)] for x, y in r] for r in p] for p in split]
        biggest = max((_area_centroid(list(p[0])) for p in split), key=lambda t: t[0])
        key = a3 or f"_{f['name']}"
        if not a3:
            unlinked.append(f["name"])
        world[key] = {"name": f["name"], "anchor": [round(biggest[1], 2), round(biggest[2], 2)], "polygons": polys}

    (OUT / "world-110m.json").write_text(json.dumps(world, separators=(",", ":")))
    (OUT / "iso3166.json").write_text(json.dumps(iso, separators=(",", ":"), ensure_ascii=False))
    manifest["outputs"] = {
        "world-110m.json": "Natural Earth 1:110m countries from world-atlas, keyed by ISO alpha-3 via the ISO numeric code; "
                           "coordinates rounded to 0.01°; anchor = area centroid of the largest polygon.",
        "iso3166.json": "ISO 3166-1 alpha-3 -> alpha-2, numeric, English name (i18n-iso-countries).",
        "shapes_without_iso_code": unlinked,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"{len(world)} shapes ({len(unlinked)} without an ISO code: {', '.join(unlinked)}); {len(iso)} ISO codes")


if __name__ == "__main__":
    main()
