"""Poster clean-up steps applied to the road list ([(coords, highway), ...] in projected metres).

- drop_fragments: remove tiny disconnected road clusters (default < 200 m total)
- clip_edges: clip roads to the city boundary polygon
- promote_names: keep named roads (e.g. Lutyens' Delhi radials) at least at a given tier
- load_boundary / load_water: OSM polygons, cached as GeoJSON in generator/cache/
"""
import math
from collections import defaultdict
from pathlib import Path

# Lutyens' Delhi radial and ceremonial roads. Matched by OSM `name` (case-insensitive substring).
LUTYENS_RADIALS = [
    "Kartavya Path", "Rajpath", "Janpath", "Akbar Road", "Ashoka Road", "Rafi Marg", "Sansad Marg",
    "Tolstoy Marg", "Kasturba Gandhi Marg", "Barakhamba Road", "Tughlak Road", "Prithviraj Road",
    "Shahjahan Road", "Teen Murti Marg", "Sardar Patel Marg", "Kushak Road", "Mother Teresa Crescent",
    "Gurudwara Rakab Ganj Road", "Parliament Street", "Bhagwan Das Road", "Copernicus Marg",
    "Man Singh Road", "Dr. Rajendra Prasad Road", "Krishna Menon Marg", "Aurangzeb Road",
    "Safdarjung Road", "Willingdon Crescent", "Vijay Chowk",
]


def _key(pt):
    return (round(pt[0], 1), round(pt[1], 1))


def _length(coords):
    return sum(math.dist(a, b) for a, b in zip(coords, coords[1:]))


def drop_fragments(edges, min_length_m=200.0):
    """Remove connected components whose total road length is below min_length_m."""
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for coords, _ in edges:
        ra, rb = find(_key(coords[0])), find(_key(coords[-1]))
        if ra != rb:
            parent[ra] = rb
    total = defaultdict(float)
    for coords, _ in edges:
        total[find(_key(coords[0]))] += _length(coords)
    kept = [e for e in edges if total[find(_key(e[0][0]))] >= min_length_m]
    return kept, len(edges) - len(kept)


def clip_edges(edges, boundary):
    """Clip each road to the boundary polygon (projected CRS). Returns (edges, number clipped or dropped)."""
    from shapely import prepared
    from shapely.geometry import LineString
    prep = prepared.prep(boundary)
    out, changed = [], 0
    for coords, hw in edges:
        line = LineString(coords)
        if prep.contains(line):
            out.append((coords, hw))
            continue
        changed += 1
        part = line.intersection(boundary)
        for g in getattr(part, "geoms", [part]):
            if g.geom_type == "LineString" and not g.is_empty and g.length > 0:
                out.append((list(g.coords), hw))
    return out, changed


def promote_names(edges_with_names, names, top_tier, tier_of, promote_to="primary"):
    """edges_with_names: [(coords, highway, name)]. Roads whose name matches and whose tier is below
    top_tier get highway=promote_to. Returns ([(coords, highway)], number promoted)."""
    needles = [n.lower() for n in names]
    out, n = [], 0
    for coords, hw, name in edges_with_names:
        label = " ".join(name).lower() if isinstance(name, list) else str(name or "").lower()
        t = tier_of(hw)
        if t is not None and t > top_tier and any(x in label for x in needles):
            hw, n = promote_to, n + 1
        out.append((coords, hw))
    return out, n


def load_boundary(place, crs, cache):
    """City boundary polygon in `crs`, cached as GeoJSON."""
    import geopandas as gpd
    import osmnx as ox
    path = cache / f"{_slug(place)}-boundary.geojson"
    if path.exists():
        gdf = gpd.read_file(path)
    else:
        gdf = ox.geocode_to_gdf(place)[["geometry"]]
        gdf.to_file(path, driver="GeoJSON")
    return gdf.to_crs(crs).geometry.union_all()


def _fetch_cached(path, frame, crs, tags, types):
    """OSM features matching `tags` inside `frame` (a polygon in `crs`), cached as GeoJSON. Returns them in `crs`, or None."""
    import json
    import geopandas as gpd
    import osmnx as ox
    if not path.exists():
        area = gpd.GeoSeries([frame], crs=crs).to_crs(4326).iloc[0]
        try:
            gdf = ox.features_from_polygon(area, tags)
            gdf = gdf[gdf.geometry.geom_type.isin(types)][["geometry"]]
        except ox._errors.InsufficientResponseError:    # nothing of this kind here, e.g. no coast inland
            gdf = None
        if gdf is None or gdf.empty:
            path.write_text('{"type": "FeatureCollection", "features": []}', encoding="utf-8")
        else:
            gdf.to_file(path, driver="GeoJSON")
    if not json.loads(path.read_text(encoding="utf-8"))["features"]:
        return None
    return gpd.read_file(path).to_crs(crs).geometry


def _polygons(geom):
    return [g for g in getattr(geom, "geoms", [geom]) if g.geom_type == "Polygon" and not g.is_empty]


def load_water(place, boundary, crs, cache):
    """Water polygons (rivers, lakes) inside the boundary, as a list of shapely polygons in `crs`.
    `place` names the cache file; `boundary` is any polygon: the city outline or the square being drawn."""
    found = _fetch_cached(cache / f"{_slug(place)}-water.geojson", boundary, crs,
                          {"natural": "water", "waterway": "riverbank"}, ["Polygon", "MultiPolygon"])
    return [] if found is None else _polygons(found.union_all().intersection(boundary))


def load_sea(key, frame, crs, cache):
    """Sea polygons inside `frame`, worked out from OSM coastlines (OSM has no sea polygons of its own)."""
    found = _fetch_cached(cache / f"{_slug(key)}-coast.geojson", frame, crs,
                          {"natural": "coastline"}, ["LineString", "MultiLineString", "Polygon"])
    if found is None:
        return []
    lines = []
    for g in found:
        if g.geom_type == "Polygon":                    # a closed coastline way (an island) comes back as a polygon
            from shapely.geometry.polygon import orient
            g = orient(g, 1.0).exterior                 # OSM islands run anticlockwise: land on the left
        lines += list(getattr(g, "geoms", [g]))
    return sea_from_coastline(lines, frame)


def sea_from_coastline(lines, frame):
    """Cut `frame` along the coastlines and keep the pieces on the sea side. OSM coastlines have land on their left and
    water on their right, so a piece is sea when more of the coastline touching it has that piece on the right."""
    from shapely.geometry import LineString, Point
    from shapely.ops import polygonize, unary_union
    clipped = []
    for line in lines:
        part = line.intersection(frame)
        clipped += [g for g in getattr(part, "geoms", [part]) if g.geom_type in ("LineString", "LinearRing") and g.length > 0]
    if not clipped:
        return []
    faces = list(polygonize(unary_union([frame.boundary, *clipped])))
    votes = [0] * len(faces)
    from shapely.strtree import STRtree
    tree = STRtree(faces)
    for line in clipped:
        pts = list(line.coords)
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
            if length == 0:
                continue
            nx, ny = (y2 - y1) / length, -(x2 - x1) / length        # unit normal pointing right of travel
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            for sign, vote in ((1, length), (-1, -length)):
                probe = Point(mx + sign * nx * 0.5, my + sign * ny * 0.5)
                for i in tree.query(probe, predicate="within"):
                    votes[i] += vote
    return [f for f, v in zip(faces, votes) if v > 0]


def _slug(text):
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")
