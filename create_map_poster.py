"""Minimal map posters of any place, drawn from OpenStreetMap.

    python create_map_poster.py "Venice, Italy" --theme blueprint --distance 2500
"""
import argparse
import hashlib
import json
import math
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np
import requests
import shapely
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties, findfont, get_font
from matplotlib.patches import PathPatch
from matplotlib.path import Path as MplPath
from matplotlib.textpath import TextPath
from matplotlib.transforms import Affine2D
from shapely.geometry import LineString, Polygon, box
from shapely.ops import polygonize, unary_union

ROOT = Path(__file__).resolve().parent
THEMES_DIR = ROOT / "themes"
FONTS_DIR = ROOT / "fonts"
POSTERS_DIR = ROOT / "posters"
CACHE_DIR = ROOT / "cache"

USER_AGENT = "maptoposter/1.0"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
PHOTON = "https://photon.komoot.io/api/"       # Nominatim doesn't allow search-as-you-type; Photon does
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

EARTH_RADIUS = 6371008.8
DEFAULT_DISTANCE = 6000
MIN_DISTANCE, MAX_DISTANCE = 500, 30000
DEFAULT_THEME = "japanese_ink"
FORMATS = ("png", "svg", "pdf")
SIZES = {"12x16": (12, 16), "18x24": (18, 24), "a4": (8.27, 11.69), "a3": (11.69, 16.54), "a2": (16.54, 23.39)}

# Road classes, least important first: (theme colour, line width in points, OSM highway values).
ROADS = [
    ("road_residential", 0.45, ("footway", "path", "steps", "pedestrian", "track", "service")),
    ("road_residential", 0.55, ("residential", "living_street", "unclassified", "road")),
    ("road_tertiary", 0.9, ("tertiary", "tertiary_link")),
    ("road_secondary", 1.2, ("secondary", "secondary_link")),
    ("road_primary", 1.6, ("primary", "primary_link", "trunk", "trunk_link")),
    ("road_motorway", 2.1, ("motorway", "motorway_link")),
]
ROAD_CLASS = {kind: i for i, (_, _, kinds) in enumerate(ROADS) for kind in kinds}


DOWNLOADING = threading.Lock()

# Slow steps take report(text), called at least once a second with what is happening.
# It may raise Cancelled to stop the work.


class PosterError(Exception):
    """A problem worth showing to the user as a plain sentence."""


class Cancelled(PosterError):
    """Nobody wants the result any more."""


def silent(text):
    pass


# --- Places and data ---------------------------------------------------------

def write_json(path, data):
    """Save through a temporary file, so an interrupted run never leaves half a cache entry."""
    path.parent.mkdir(exist_ok=True)
    partial = path.with_suffix(f".{threading.get_ident()}.tmp")
    partial.write_text(json.dumps(data), encoding="utf-8")
    partial.replace(path)
    return data


def find_place(query):
    """Geocode free text to {country, lat, lon}."""
    key = hashlib.sha1(" ".join(query.lower().split()).encode()).hexdigest()
    path = CACHE_DIR / f"place_{key}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        response = requests.get(
            NOMINATIM, timeout=20,
            params={"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 1, "accept-language": "en"},
            headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        results = response.json()
    except requests.RequestException as error:
        raise PosterError("Couldn't reach the place search. Check your connection and try again.") from error
    if not results:
        raise PosterError(f"Couldn't find “{query}”.")
    hit = results[0]
    return write_json(path, {"country": hit.get("address", {}).get("country", ""),
                             "lat": float(hit["lat"]), "lon": float(hit["lon"])})


@lru_cache(maxsize=256)
def suggest_places(text, limit=6):
    """Places matching half-typed text, cities first: [{name, detail, country, lat, lon}]."""
    def search(**extra):
        response = requests.get(PHOTON, params={"q": text, "limit": 20, "lang": "en", **extra},
                                headers={"User-Agent": USER_AGENT}, timeout=10)
        response.raise_for_status()
        return response.json()["features"]
    try:
        features = search(layer=["city", "district", "locality"]) or search()    # else landmarks, streets…
    except (requests.RequestException, ValueError, KeyError) as error:
        raise PosterError("Search isn't answering. Check your connection and try again.") from error
    return rank_places(features)[:limit]


def rank_places(features):
    size = {"city": 0, "town": 1, "borough": 2, "suburb": 2, "municipality": 2}
    features = sorted(features, key=lambda f: size.get(f["properties"].get("osm_value"), 3))    # stable
    places, seen = [], set()
    for feature in features:
        info = feature["properties"]
        name, country = info.get("name"), info.get("country", "")
        parts = [part for part in (info.get("city"), info.get("state"), country) if part and part != name]
        detail = ", ".join(dict.fromkeys(parts))
        if name and (name, detail) not in seen:
            seen.add((name, detail))
            lon, lat = feature["geometry"]["coordinates"]
            places.append({"name": name, "detail": detail, "country": country, "lat": lat, "lon": lon})
    return places


def road_kinds(distance):
    """Which roads to show. Alleys are a city's texture up close and noise from afar."""
    first = 2 if distance > 20000 else 1
    kinds = [kind for _, _, group in ROADS[first:] for kind in group]
    if distance <= 8000:
        kinds.append("service")
    if distance <= 5000:
        kinds += ["footway", "path", "steps", "pedestrian", "track"]
    return kinds


def region(lat, lon, half_width, half_height):
    """South, west, north, east of a rectangle given in metres."""
    dlat = math.degrees(half_height / EARTH_RADIUS)
    dlon = math.degrees(half_width / EARTH_RADIUS / math.cos(math.radians(lat)))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def build_query(bounds, kinds):
    """One Overpass query for everything on the poster."""
    return f"""[out:json][timeout:120][bbox:{",".join(f"{edge:.5f}" for edge in bounds)}];
(
way[highway~"^({'|'.join(kinds)})$"][footway!~"^(sidewalk|crossing)$"][service!~"^(parking_aisle|driveway|drive-through)$"][area!=yes];
way[natural=coastline];
way[waterway~"^(river|canal)$"][tunnel!~"."];
wr[natural=water];
wr[waterway=riverbank];
wr[leisure~"^(park|golf_course)$"];
wr[landuse~"^(forest|cemetery|recreation_ground)$"];
wr[natural=wood];
);
out geom qt;"""


def post_query(url, query):
    """One request to one server: (elements or None, seconds it asked us to wait)."""
    try:
        response = requests.post(url, data={"data": query}, timeout=(10, 150), headers={"User-Agent": USER_AGENT})
        if response.status_code == 400:
            raise PosterError("The map server rejected the request.")
        if response.ok:
            data = response.json()
            if "error" not in data.get("remark", ""):       # partial results also arrive as 200
                return data["elements"], 0
    except requests.RequestException:
        return None, 0
    retry = response.headers.get("Retry-After", "")
    return None, int(retry) if retry.isdigit() else 0


def query_overpass(query, report=silent, patience=150, quiet=15):
    """Ask the public servers until one answers or patience runs out.

    One server is asked at a time. If it stays quiet, a second is asked as well and the first answer
    wins. Busy servers are rested. Requests run on their own threads, so giving up is immediate.
    """
    deadline = time.monotonic() + patience
    ready = dict.fromkeys(OVERPASS, 0.0)
    rest = dict.fromkeys(OVERPASS, 5)
    asked = {}                      # server: when we asked it
    answers = queue.Queue()

    def ask(url):
        try:
            answers.put((url, *post_query(url, query), None))
        except Exception as error:
            answers.put((url, None, 0, error))

    while True:
        now = time.monotonic()
        if now > deadline:
            raise PosterError("The OpenStreetMap servers are too busy right now. Try again in a few minutes.")
        idle = [url for url in OVERPASS if url not in asked]
        url = min(idle, key=ready.get, default=None)
        waiting_long = len(asked) == 1 and now - max(asked.values()) > quiet
        if url and ready[url] <= now and (not asked or waiting_long):
            asked[url] = now
            threading.Thread(target=ask, args=(url,), daemon=True).start()
        if asked:
            report("Downloading the map")
        else:
            report(f"Map servers are busy. Trying again in {math.ceil(ready[url] - now)} s")
        try:
            url, elements, pause, error = answers.get(timeout=0.5)
        except queue.Empty:
            continue
        if error:
            raise error
        if elements is not None:
            return elements
        del asked[url]
        ready[url] = time.monotonic() + max(rest[url], pause)
        rest[url] *= 2


def find_cached_map(bounds, kinds):
    """A saved map that covers these bounds with at least this much detail."""
    for path in CACHE_DIR.glob("map_*.json"):
        *edges, detail = path.stem.split("_")[1:]
        south, west, north, east = map(float, edges)
        if (south <= bounds[0] and west <= bounds[1] and north >= bounds[2] and east >= bounds[3]
                and int(detail) >= len(kinds)):         # each level of detail contains the one before
            return path
    return None


def fetch_map(lat, lon, half_width, half_height, report=silent):
    """Path to saved OSM data covering the area, downloading it if needed."""
    bounds, kinds = region(lat, lon, half_width, half_height), road_kinds(min(half_width, half_height))
    path = find_cached_map(bounds, kinds)
    if path:
        return path
    while not DOWNLOADING.acquire(timeout=0.5):         # the servers are shared: one request at a time
        report("Waiting for another download")
    try:
        path = find_cached_map(bounds, kinds)
        if path:
            return path
        # A quarter extra on each axis, so nudging the centre needs no new download.
        bounds = region(lat, lon, half_width * 1.25, half_height * 1.25)
        elements = query_overpass(build_query(bounds, kinds), report)
        path = CACHE_DIR / f"map_{'_'.join(f'{edge:.5f}' for edge in bounds)}_{len(kinds)}.json"
        write_json(path, elements)
        return path
    finally:
        DOWNLOADING.release()


# --- Geometry ----------------------------------------------------------------

@dataclass
class CityMap:
    """Everything drawn on a poster, in metres from its centre."""
    half_width: float
    half_height: float
    roads: list       # one list of coordinate arrays per entry in ROADS
    streams: list
    water: object
    parks: object


def polygons(geometry):
    """The polygon parts of any geometry."""
    return [part for part in shapely.get_parts(geometry).tolist()
            if part.geom_type == "Polygon" and not part.is_empty] if geometry.geom_type != "GeometryCollection" \
        else [p for part in geometry.geoms for p in polygons(part)]


def sea_from_coastline(lines, frame):
    """Turn coastlines into sea. OSM draws them with land on the left, water on the right."""
    lines = [line for line in lines if line.intersects(frame)]
    if not lines:
        return Polygon()
    faces = list(polygonize(unary_union([line.intersection(frame) for line in lines] + [frame.boundary])))
    tree = shapely.STRtree(faces)
    votes = np.zeros(len(faces))
    for line in lines:
        xy = shapely.get_coordinates(line)
        step = np.diff(xy, axis=0)
        length = np.hypot(*step.T)
        keep = length > 0
        middle, step, length = (xy[:-1] + step / 2)[keep], step[keep], length[keep]
        right = np.column_stack([step[:, 1], -step[:, 0]]) / length[:, None] * 0.5
        for side, sign in ((right, 1), (-right, -1)):
            points, hits = tree.query(shapely.points(middle + side), predicate="within")
            np.add.at(votes, hits, sign * length[points])
    return unary_union([face for face, vote in zip(faces, votes) if vote > 0])


def build_map(elements, lat, lon, half_width, half_height):
    """Project raw OSM elements to metres and sort them into layers."""
    scale = np.array([math.cos(math.radians(lat)), 1]) * math.radians(1) * EARTH_RADIUS
    frame = box(-half_width, -half_height, half_width, half_height)

    def project(geometry):
        points = [(p["lon"], p["lat"]) for p in geometry or () if p]
        return (np.array(points) - (lon, lat)) * scale if len(points) > 1 else None

    def area(element):
        if element["type"] == "way":
            xy = project(element.get("geometry"))
            closed = xy is not None and len(xy) > 3 and np.array_equal(xy[0], xy[-1])
            return shapely.make_valid(Polygon(xy)) if closed else None
        rings = {"outer": [], "inner": []}
        for member in element.get("members", ()):
            xy = project(member.get("geometry"))
            if xy is not None:
                rings["inner" if member.get("role") == "inner" else "outer"].append(LineString(xy))
        outer, inner = (unary_union(list(polygonize(unary_union(r)))) if r else Polygon() for r in rings.values())
        return outer.difference(inner)

    roads, streams, coast = [[] for _ in ROADS], [], []
    water, parks = [], []
    for element in elements:
        tags = element.get("tags", {})
        if "highway" in tags:
            xy = project(element.get("geometry"))
            if xy is not None and tags["highway"] in ROAD_CLASS:
                roads[ROAD_CLASS[tags["highway"]]].append(xy)
        elif tags.get("natural") == "coastline":
            xy = project(element.get("geometry"))
            if xy is not None:
                coast.append(LineString(xy))
        elif tags.get("waterway") in ("river", "canal"):
            xy = project(element.get("geometry"))
            if xy is not None:
                streams.append(xy)
        else:
            shape = area(element)
            if shape is not None and not shape.is_empty:
                is_water = tags.get("natural") == "water" or tags.get("waterway") == "riverbank"
                (water if is_water else parks).append(shape)

    speck = (min(half_width, half_height) / 250) ** 2     # too small to read as a shape

    def layer(shapes):
        clipped = shapely.intersection(np.array(shapes, dtype=object), frame) if shapes else []
        return unary_union([p for shape in clipped for p in polygons(shape) if p.area > speck])

    return CityMap(half_width, half_height, roads, streams,
                   layer(water + [sea_from_coastline(coast, frame)]), layer(parks))


@lru_cache(maxsize=4)
def load_map(path, lat, lon, half_width, half_height):
    kinds = {None, *road_kinds(min(half_width, half_height))}
    elements = [element for element in json.loads(path.read_text(encoding="utf-8"))
                if element.get("tags", {}).get("highway") in kinds]
    city = build_map(elements, lat, lon, half_width, half_height)
    if not any(city.roads) and city.water.is_empty:
        raise PosterError("There's nothing mapped here. Try a larger distance.")
    return city


# --- Themes ------------------------------------------------------------------

def get_available_themes():
    return sorted(path.stem for path in THEMES_DIR.glob("*.json"))


def load_theme(name):
    if name not in get_available_themes():
        raise PosterError(f"No theme called “{name}”. Available: {', '.join(get_available_themes())}")
    return json.loads((THEMES_DIR / f"{name}.json").read_text(encoding="utf-8"))


# --- Drawing -----------------------------------------------------------------

def format_coordinates(lat, lon):
    return f"{abs(lat):.4f}° {'N' if lat >= 0 else 'S'}   {abs(lon):.4f}° {'E' if lon >= 0 else 'W'}"


def pick_font(text, weight):
    """Roboto, or an installed font when Roboto lacks the characters (e.g. 東京)."""
    path = str(FONTS_DIR / f"Roboto-{weight}.ttf")
    needed = {ord(c) for c in text if not c.isspace()}
    if needed <= get_font(path).get_charmap().keys():
        return path
    for family in ("Noto Sans CJK JP", "Noto Sans JP", "Yu Gothic", "Hiragino Sans", "Microsoft YaHei",
                   "PingFang SC", "Malgun Gothic", "Segoe UI", "Arial Unicode MS", "DejaVu Sans"):
        try:
            path = findfont(FontProperties(family=family), fallback_to_default=False)
        except ValueError:
            continue
        if needed <= get_font(path).get_charmap().keys():
            return path
    raise PosterError(f"No installed font can draw “{text}”. Try --title with another spelling.")


def draw_text(fig, text, x, y, size, color, weight="Regular", tracking=0.0, align="left", max_width=None, alpha=1):
    """Set a line of letterspaced type as outlines. Units are inches; size is the em."""
    font = FontProperties(fname=pick_font(text, weight))
    face = get_font(font.get_file())
    face.set_size(100, 72)
    outlines, cursor = [], 0.0
    for char in text:
        if not char.isspace():
            outlines.append(TextPath((cursor, 0), char, size=100, prop=font, usetex=False))
        cursor += face.load_char(ord(char)).linearHoriAdvance / 65536 + tracking * 100
    outline = MplPath.make_compound_path(*outlines)
    left, right = outline.vertices[outline.codes != MplPath.CLOSEPOLY][:, 0].min(), \
        outline.vertices[outline.codes != MplPath.CLOSEPOLY][:, 0].max()
    scale = size / 100
    if max_width:
        scale = min(scale, max_width / (right - left))
    anchor = left if align == "left" else right
    place = Affine2D().translate(-anchor, 0).scale(scale).translate(x, y) + fig.dpi_scale_trans
    fig.add_artist(PathPatch(outline, transform=place, facecolor=color, edgecolor="none", alpha=alpha))


def layout(size):
    """Page geometry in inches: margin, map width, map height, map bottom."""
    width, height = size
    margin = 0.07 * width
    caption = 0.155 * width
    return margin, width - 2 * margin, height - 2 * margin - caption, margin + caption


def map_extent(distance, size):
    """Half width and height in metres; distance reaches the nearest edge."""
    _, width, height, _ = layout(size)
    unit = distance / min(width, height)
    return round(width * unit, 1), round(height * unit, 1)


def draw_poster(city, theme, title, subtitle, lat, lon, size=SIZES["12x16"]):
    width, height = size
    margin, map_w, map_h, map_y = layout(size)
    u = width / 12                                        # everything scales from a 12 inch page
    fig = Figure(figsize=size, facecolor=theme["bg"])
    ax = fig.add_axes([margin / width, map_y / height, map_w / width, map_h / height])
    ax.set(xlim=(-city.half_width, city.half_width), ylim=(-city.half_height, city.half_height))
    ax.axis("off")

    def fill(shape, color, zorder):
        rings = [ring.coords for p in polygons(shape) for ring in (p.exterior, *p.interiors)]
        if rings:
            path = MplPath.make_compound_path(*[MplPath(np.asarray(r), closed=True) for r in rings])
            ax.add_patch(PathPatch(path, facecolor=color, edgecolor="none", zorder=zorder))

    def stroke(lines, color, line_width, zorder):
        if lines:
            ax.add_collection(LineCollection(lines, colors=color, linewidths=line_width, zorder=zorder,
                                             capstyle="round", joinstyle="round"), autolim=False)

    # Streets thin out as the view widens, so dense cities keep their hierarchy.
    weight = u * float(np.clip((6000 / min(city.half_width, city.half_height)) ** 0.6, 0.45, 1.8))
    fill(city.parks, theme["parks"], 1)
    stroke(city.streams, theme["water"], 1.6 * weight, 2)
    fill(city.water, theme["water"], 2)
    for i, (color, line_width, _) in enumerate(ROADS):
        stroke(city.roads[i], theme[color], line_width * weight, 3 + i)

    ink, edge = theme["text"], width - margin
    title_y = margin + 0.42 * u
    draw_text(fig, title.upper(), margin, title_y, 0.74 * u, ink, "Regular", 0.14, max_width=map_w * 0.68)
    if subtitle:
        draw_text(fig, subtitle.upper(), margin, margin, 0.17 * u, ink, "Regular", 0.22, max_width=map_w * 0.6, alpha=.75)
    draw_text(fig, format_coordinates(lat, lon), edge, title_y, 0.17 * u, ink, "Regular", 0.08, "right", alpha=.75)
    draw_text(fig, "© OpenStreetMap contributors", edge, margin, 0.095 * u, ink, "Regular", 0.04, "right", alpha=.5)
    return fig


def load_area(lat, lon, distance=DEFAULT_DISTANCE, size="12x16", report=silent):
    """The map for a page centred here. Repeat calls are cached."""
    if size not in SIZES:
        raise PosterError(f"Size must be one of {', '.join(SIZES)}.")
    if not MIN_DISTANCE <= distance <= MAX_DISTANCE:
        raise PosterError(f"Distance must be between {MIN_DISTANCE} and {MAX_DISTANCE} metres.")
    extent = map_extent(distance, SIZES[size])
    path = fetch_map(lat, lon, *extent, report)
    report("Drawing")
    return load_map(path, lat, lon, *extent)


def make_poster(query, theme=DEFAULT_THEME, distance=DEFAULT_DISTANCE, size="12x16",
                title=None, subtitle=None, center=None, report=silent):
    """Go from a place name to a finished figure."""
    colors = load_theme(theme)
    place = find_place(query)
    lat, lon = center or (place["lat"], place["lon"])
    city = load_area(lat, lon, distance, size, report)
    return draw_poster(city, colors, title or query.split(",")[0].strip(),
                       place["country"] if subtitle is None else subtitle, lat, lon, SIZES[size])


def parse_center(text):
    """Read "lat,lon" in decimal degrees."""
    try:
        lat, lon = (float(part) for part in text.split(","))
    except ValueError:
        lat = lon = math.nan
    if not (abs(lat) <= 85 and abs(lon) <= 180):
        raise PosterError("The centre should look like 45.4340,12.3388.")
    return lat, lon


def output_path(name, theme, extension):
    slug = re.sub(r"[^\w]+", "_", name.lower()).strip("_") or "poster"
    return POSTERS_DIR / f"{slug}_{theme}_{datetime.now():%Y%m%d_%H%M%S}.{extension}"


# --- Command line ------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Minimal map posters of any place.")
    parser.add_argument("place", nargs="?", help='e.g. "Venice, Italy"')
    parser.add_argument("-c", "--city", help=argparse.SUPPRESS)       # original spelling, still accepted
    parser.add_argument("-C", "--country", help=argparse.SUPPRESS)
    parser.add_argument("-t", "--theme", default=DEFAULT_THEME, help=f"colour theme (default: {DEFAULT_THEME})")
    parser.add_argument("-d", "--distance", type=int, default=DEFAULT_DISTANCE,
                        help=f"metres from the centre to the nearest edge (default: {DEFAULT_DISTANCE})")
    parser.add_argument("--center", metavar="LAT,LON", help="centre the map here (use --center=-33.86,151.21 for the south)")
    parser.add_argument("-s", "--size", choices=SIZES, default="12x16", help="page size (default: 12x16 inches)")
    parser.add_argument("-f", "--format", choices=FORMATS, default="png")
    parser.add_argument("--title", help="replace the place name")
    parser.add_argument("--subtitle", help="replace the country")
    parser.add_argument("-o", "--output", type=Path, help="where to save (default: posters/)")
    parser.add_argument("--list-themes", action="store_true")
    args = parser.parse_args(argv)
    if not args.place and args.city:
        args.place = ", ".join(filter(None, (args.city, args.country)))
        args.title = args.title or args.city
        args.subtitle = args.country if args.subtitle is None else args.subtitle
    if not args.place and not args.list_themes:
        parser.error('name a place, e.g. "Venice, Italy"')
    if args.output and args.output.suffix:
        args.format = args.output.suffix[1:].lower()
        if args.format not in FORMATS:
            parser.error(f"can save {', '.join(FORMATS)}, not {args.output.suffix}")
    return args


def printer():
    """A report() that prints each new step once, leaving out the countdowns."""
    last = None

    def report(text):
        nonlocal last
        step = text.split(".")[0]
        if step != last:
            last = step
            print(f"  {step}…", flush=True)
    return report


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    if args.list_themes:
        for name in get_available_themes():
            print(f"{name:18}{load_theme(name).get('description', '')}")
        return
    print(f"Drawing {args.place}…", flush=True)
    try:
        fig = make_poster(args.place, args.theme, args.distance, args.size, args.title, args.subtitle,
                          parse_center(args.center) if args.center else None, printer())
        path = args.output or output_path(args.title or args.place.split(",")[0], args.theme, args.format)
        if not path.suffix:
            path = path.with_suffix("." + args.format)
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=300)
    except PosterError as error:
        sys.exit(str(error))
    print(f"Saved {path}")


if __name__ == "__main__":
    main()
