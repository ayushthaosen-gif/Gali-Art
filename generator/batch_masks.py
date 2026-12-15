"""Batch-build web masks for the cities in cities.json (resumable), then register them in ../config.js.

  python batch_masks.py                  # build every city whose assets/<id>-lines.webp is missing
  python batch_masks.py --only mumbai pune
  python batch_masks.py --write-config   # rewrite config.js `cities` from cities.json + existing masks

Per city: checks the resolved OSM area first (skips obvious mismatches, see MIN_KM2/MAX_KM2), runs
make_poster.py --formats mask, shrinks the PNG to a 1100 px WebP in ../assets/. Results go to
cache/batch_results.json. Needs internet; a big city can take many minutes.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
TMP = HERE / "cache" / "masks"
RESULTS = HERE / "cache" / "batch_results.json"
MIN_KM2 = 15
MAX_KM2 = {"India": 1000}              # default 1700. Above this Nominatim usually returned a whole district/state
DEFAULT_MAX_KM2 = 1700
DEFAULT_DIST = 9000                  # half-width in metres of the square used when no usable city boundary exists
COMMENT = '    // maps: { "<era id>": "<path to white-lines-on-transparent PNG/WebP>" }. A city/year without an entry\n    // shows the generated placeholder pattern. Make masks with: generator/batch_masks.py (or make_poster.py --formats mask)\n'
DELHI = {"id": "delhi", "name": "Delhi", "region": "India", "lat": 28.6139, "lon": 77.2090, "seed": 11,
         "maps": {"1995": "assets/delhi-1995-lines.webp", "2025": "assets/delhi-lines.webp"},
         "markDemo": "{ x: 0.715, y: 0.578 }"}  # where the preview draws a sample marker (about India Gate); kept so --write-config does not drop it


def load_cities():
    return json.loads((HERE / "cities.json").read_text(encoding="utf-8"))["cities"]


def area_km2(place):
    import osmnx as ox
    gdf = ox.geocode_to_gdf(place)
    return gdf.to_crs(gdf.estimate_utm_crs()).area.iloc[0] / 1e6, gdf.iloc[0]["display_name"]


WAIT_MIN = 60  # minutes to wait for the Overpass server to recover before giving up on a city (set by --wait-min)


def overpass_ready():
    """True when the public Overpass server answers a tiny query. When it is overloaded it returns 504/429 or hangs."""
    import requests
    try:
        r = requests.post("https://overpass-api.de/api/interpreter", timeout=25, headers={"User-Agent": "gali-art-batch"},
                          data={"data": "[out:json][timeout:10];node(28.61,77.20,28.611,77.201);out count;"})
        return r.status_code == 200
    except Exception:
        return False


def wait_for_overpass():
    t0 = time.time()
    while not overpass_ready():
        if time.time() - t0 > WAIT_MIN * 60:
            return False
        print("  Overpass busy, waiting 60 s ...", flush=True)
        time.sleep(60)
    return True


def road_data_cached(c, use_place):
    """True when make_poster.py already has this map's road graph in cache/ (same key it builds: see make_poster.py)."""
    slug = lambda t: re.sub(r"[^a-z0-9]+", "-", t.split(",")[0].lower()).strip("-") or "city"
    key = slug(c["place"]) if use_place else f"{slug(c['id'])}-{c['lat']:.3f}-{c['lon']:.3f}-{c.get('dist', DEFAULT_DIST)}"
    return (HERE / "cache" / f"{key}.graphml").exists()


def build(c, timeout_s):
    out = ASSETS / f"{c['id']}-lines.webp"
    if out.exists():
        return {"status": "exists"}
    try:
        km2, shown = area_km2(c["place"])
    except Exception as exc:
        km2, shown = None, f"no polygon ({str(exc)[:40]})"
    limit = MAX_KM2.get(c["region"], DEFAULT_MAX_KM2)
    use_place = km2 is not None and MIN_KM2 <= km2 <= limit and c.get("mode") != "square"  # "mode": "square" forces a square around the centre
    mode = "boundary" if use_place else f"square {c.get('dist', DEFAULT_DIST) / 1000:g} km half-width"
    print(f"  resolved: {shown} ({"-" if km2 is None else format(round(km2), ",")} km2) -> {mode}", flush=True)
    if not road_data_cached(c, use_place) and not wait_for_overpass():  # cached road data needs no download, so no waiting either
        return {"status": "failed", "mode": mode, "error": f"Overpass stayed unavailable for {WAIT_MIN} minutes"}
    TMP.mkdir(parents=True, exist_ok=True)
    where = ["--place", c["place"]] if use_place else ["--point", str(c["lat"]), str(c["lon"]), "--dist", str(c.get("dist", DEFAULT_DIST))]
    cmd = [sys.executable, str(HERE / "make_poster.py"), *where, "--city-name", c["name"],
           "--region", c["region"], "--coords", str(c["lat"]), str(c["lon"]), "--name", c["id"],
           "--formats", "mask", "--out", str(TMP)]
    r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, timeout=timeout_s)
    png = TMP / f"{c['id']}-2025-lines.png"
    if r.returncode or not png.exists():
        return {"status": "failed", "mode": mode, "error": (r.stderr or r.stdout)[-400:]}
    from PIL import Image
    im = Image.open(png)
    im = im.resize((1100, round(im.height * 1100 / im.width)), Image.LANCZOS)
    im.save(out, "WEBP", quality=80, method=6)
    png.unlink()
    water = TMP / f"{c['id']}-2025-water.png"
    if water.exists():
        save_webp(water, ASSETS / f"{c['id']}-water.webp")
    return {"status": "ok", "mode": mode, "km2": km2 and round(km2), "resolved": shown, "kb": out.stat().st_size // 1024}


NO_WATER = HERE / "cache" / "no_water.json"   # maps that have no water at all, so they are not asked for again


def save_webp(png, out):
    from PIL import Image
    im = Image.open(png)
    im.resize((1100, round(im.height * 1100 / im.width)), Image.LANCZOS).save(out, "WEBP", quality=80, method=6)
    png.unlink()


def water_all(cities, rounds):
    """Build assets/<id>[-year]-water.webp for every website map that lacks one. Road data comes from cache; water and
    coastline need the Overpass server, so failures are retried in later rounds."""
    results = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    jobs = [("delhi", 2025, ["--place", "Delhi, India"], "delhi"),
            ("delhi", 1995, ["--place", "Delhi, India", "--year", "1995", "--extent-auto", "--extent-threshold", "3500",
                             "--extent-min-blob", "200"], "delhi-1995")]
    for c in cities:
        if (ASSETS / f"{c['id']}-lines.webp").exists():
            square = c.get("mode") == "square" or results.get(c["id"], {}).get("mode", "boundary").startswith("square")
            where = (["--point", str(c["lat"]), str(c["lon"]), "--dist", str(c.get("dist", DEFAULT_DIST))] if square
                     else ["--place", c["place"]])
            jobs.append((c["id"], 2025, where, c["id"]))
    none = set(json.loads(NO_WATER.read_text())) if NO_WATER.exists() else set()
    for attempt in range(1, rounds + 1):
        left = [j for j in jobs if j[3] not in none and not (ASSETS / f"{j[3]}-water.webp").exists()]
        if not left:
            break
        print(f"round {attempt}: {len(left)} maps to do", flush=True)
        for cid, year, where, asset in left:
            cmd = [sys.executable, str(HERE / "make_poster.py"), *where, "--name", cid, "--formats", "watermask", "--out", str(TMP)]
            if "--year" not in where:
                cmd += ["--year", str(year)]
            try:
                r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, timeout=900)
            except subprocess.TimeoutExpired:
                print(f"[{asset}] timed out", flush=True)
                continue
            png = TMP / f"{cid}-{year}-water.png"
            if r.returncode == 0 and png.exists():
                save_webp(png, ASSETS / f"{asset}-water.webp")
                print(f"[{asset}] ok", flush=True)
            elif r.returncode == 0:
                none.add(asset)
                NO_WATER.write_text(json.dumps(sorted(none)))
                print(f"[{asset}] no water here", flush=True)
            else:
                last = (r.stderr or r.stdout).strip().splitlines()[-1]
                print(f"[{asset}] failed: {last[:120]}", flush=True)
                if "error:" in last and "Overpass" not in last and "overpass" not in last:   # a bug or bad option, not a busy server
                    sys.exit("Stopping: this will not fix itself by waiting.")
        time.sleep(60)
    missing = [j[3] for j in jobs if j[3] not in none and not (ASSETS / f"{j[3]}-water.webp").exists()]
    print("still missing:", missing or "none", flush=True)


def write_config(cities):
    path = HERE.parent / "config.js"
    text = path.read_text(encoding="utf-8")
    facts_path = HERE / "city_facts.json"
    facts = json.loads(facts_path.read_text(encoding="utf-8")) if facts_path.exists() else {}
    entries = [DELHI] + [dict(c, seed=20 + i, maps={"2025": f"assets/{c['id']}-lines.webp"})
                         for i, c in enumerate(cities) if (ASSETS / f"{c['id']}-lines.webp").exists()]
    rows = []
    for c in entries:
        f = facts.get(c["id"])
        fact_js = ("      facts: { " + ", ".join(f"{k}: {v}" for k, v in f.items()) + " },\n") if f else ""
        maps_js = ", ".join(f'"{y}": "{p}"' for y, p in c["maps"].items())
        mark_js = f',\n      markDemo: {c["markDemo"]}' if c.get("markDemo") else ""
        have = {y: p.replace("-lines.webp", "-water.webp") for y, p in c["maps"].items()}
        water_js = ", ".join(f'"{y}": "{p}"' for y, p in have.items() if (ASSETS.parent / p).exists())
        if water_js:
            mark_js = f",\n      water: {{ {water_js} }}" + mark_js
        rows.append(f'    {{ id: "{c["id"]}", name: "{c["name"]}", seed: {c["seed"]}, region: "{c["region"]}", '
                    f'lat: {c["lat"]}, lon: {c["lon"]},\n{fact_js}      maps: {{ {maps_js} }}{mark_js} }}')
    block = "  cities: [\n" + COMMENT + ",\n".join(rows) + "\n  ],"
    new, n = re.subn(r"  cities: \[.*?\n  \],", lambda m: block, text, count=1, flags=re.S)
    if n != 1:
        sys.exit("Could not find the cities block in config.js")
    path.write_text(new, encoding="utf-8")
    print(f"config.js: {len(entries)} cities (Delhi + {len(entries) - 1})")
    try:  # keep the website's map-position file (data/geo.json) in step with the maps
        import city_geo
        city_geo.main()
    except Exception as exc:
        print("WARNING: data/geo.json not refreshed:", exc)


def georef_all(cities):
    """Record where each existing map sits on the earth (cache/georef/*.json) by replaying its build recipe in --georef mode.
    Uses the cached road data, so it needs no downloads. New cities get this automatically when their mask is built."""
    results = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    jobs = [("delhi", 2025, ["--place", "Delhi, India"]),
            ("delhi", 1995, ["--place", "Delhi, India", "--year", "1995", "--extent-auto", "--extent-threshold", "3500", "--extent-min-blob", "200"])]
    for c in cities:
        if not (ASSETS / f"{c['id']}-lines.webp").exists():
            continue
        mode = results.get(c["id"], {}).get("mode", "boundary")
        where = (["--place", c["place"]] if mode == "boundary"
                 else ["--point", str(c["lat"]), str(c["lon"]), "--dist", str(c.get("dist", DEFAULT_DIST))])
        jobs.append((c["id"], 2025, where))
    for cid, year, where in jobs:
        print(f"[{cid} {year}]", flush=True)
        cmd = [sys.executable, str(HERE / "make_poster.py"), *where, "--name", cid, "--year", str(year), "--georef", "--no-water"]
        if "--year" in where:  # the 1995 recipe already carries its own --year
            cmd = [sys.executable, str(HERE / "make_poster.py"), *where, "--name", cid, "--georef", "--no-water"]
        r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
        print("  ->", "ok" if r.returncode == 0 else "FAILED " + (r.stderr or r.stdout)[-300:], flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="City ids to build")
    ap.add_argument("--write-config", action="store_true")
    ap.add_argument("--water", action="store_true", help="Build the website water image for every map that lacks one")
    ap.add_argument("--rounds", type=int, default=20, help="With --water: how many passes to make over failed maps")
    ap.add_argument("--georef", action="store_true", help="Record the geographic extent of every existing map (no downloads)")
    ap.add_argument("--timeout-min", type=int, default=45)
    ap.add_argument("--wait-min", type=int, default=60, help="Minutes to wait for the Overpass server to recover before skipping a city")
    args = ap.parse_args()
    global WAIT_MIN
    WAIT_MIN = args.wait_min
    cities = load_cities()
    if args.write_config:
        return write_config(cities)
    if args.water:
        return water_all(cities, args.rounds)
    if args.georef:
        return georef_all(cities)
    results = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    for c in cities:
        if args.only and c["id"] not in args.only:
            continue
        print(f"[{c['id']}]", flush=True)
        t0 = time.time()
        try:
            res = build(c, args.timeout_min * 60)
        except Exception as exc:  # keep going; one bad city must not stop the batch
            res = {"status": "failed", "error": str(exc)[-400:]}
        res["minutes"] = round((time.time() - t0) / 60, 1)
        print(f"  -> {res['status']} {res.get('kb', '')}", flush=True)
        if res["status"] != "exists":
            results[c["id"]] = res
            RESULTS.write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
