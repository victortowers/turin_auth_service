"""Build d4's geoencoder raster from the existing graph arrays and OSM PBF.

This does not reconstruct or store another OSM graph. It reads
``node_ids.npy`` and ``node_coords.npy`` from the graph cache, maps eligible
two-way road ways onto those existing node rows, streams building footprints
to a temporary SQLite work table, and writes one new ``uint64`` NumPy raster.
The runtime only needs that raster; the work table and indexes are deleted.

Anchors only represent buildings snapped to the same OSM way. Ambiguous snaps,
one-way roads, insufficient property/area/road coverage, and conflicting raster
cells are left unavailable (zero). Building counts are an OSM heuristic, not
a formal anonymity guarantee. Turn restrictions and incomplete OSM properties
also limit the quality of any result made from public OSM data.
"""

from __future__ import annotations

import argparse
import json
import math
import resource
import shutil
import sqlite3
import tempfile
import time
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import osmium
from scipy.spatial import cKDTree

EARTH_RADIUS_M = 6_378_137.0
HIGHWAYS = {
    "residential", "unclassified", "living_street", "service", "road",
    "tertiary", "tertiary_link", "secondary", "secondary_link",
}
MAX_SNAP_M = 100.0
MAX_DISPLACEMENT_M = 200.0
MIN_PROPERTIES = 5
MIN_AREA_M2 = 1_000.0
MIN_ROAD_M = 100.0
CELL_SIZE_M = 50.0
ROAD_TILE_M = 100.0
PROPERTY_ROAD_RADIUS_M = 10.0
CONFLICT = np.iinfo(np.uint64).max


def project(lon: float, lat: float) -> tuple[float, float]:
    lat = min(85.05112878, max(-85.05112878, lat))
    x = EARTH_RADIUS_M * math.radians(lon)
    y = EARTH_RADIUS_M * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    return x, y


def project_array(coords: np.ndarray) -> np.ndarray:
    """Project the existing (latitude, longitude) cache without copying it."""
    xy = np.empty(coords.shape, dtype=np.float64)
    lat = np.clip(coords[:, 0].astype(np.float64), -85.05112878, 85.05112878)
    xy[:, 0] = coords[:, 1].astype(np.float64) * (math.pi * EARTH_RADIUS_M / 180.0)
    xy[:, 1] = EARTH_RADIUS_M * np.log(np.tan(math.pi / 4 + np.deg2rad(lat) / 2))
    return xy


def load_region(shape_path: Path, cell_size: float) -> tuple[tuple[float, float, float, float], list[tuple[float, float]]]:
    doc = json.loads(shape_path.read_text())
    points = [project(lon, lat) for lon, lat in doc["features"][0]["geometry"]["coordinates"][0]]
    min_x = math.floor(min(x for x, _ in points) / cell_size) * cell_size
    max_x = math.ceil(max(x for x, _ in points) / cell_size) * cell_size
    min_y = math.floor(min(y for _, y in points) / cell_size) * cell_size
    max_y = math.ceil(max(y for _, y in points) / cell_size) * cell_size
    return (min_x, min_y, max_x, max_y), points


def point_in_ring(x: float, y: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    previous_x, previous_y = ring[-1]
    for current_x, current_y in ring:
        if (current_y > y) != (previous_y > y):
            crossing_x = (previous_x - current_x) * (y - current_y) / (previous_y - current_y) + current_x
            if x < crossing_x:
                inside = not inside
        previous_x, previous_y = current_x, current_y
    return inside


def scanline_intervals(points: list[tuple[float, float]], y: float) -> list[tuple[float, float]]:
    crossings = []
    for (x1, y1), (x2, y2) in pairwise(points):
        if (y1 <= y < y2) or (y2 <= y < y1):
            crossings.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
    crossings.sort()
    return list(zip(crossings[::2], crossings[1::2], strict=False))


def polygon_metrics(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    twice_area = cx = cy = 0.0
    for (x1, y1), (x2, y2) in pairwise(points):
        cross = x1 * y2 - x2 * y1
        twice_area += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(twice_area) < 1e-6:
        return 0.0, 0.0, 0.0, 0.0
    area = abs(twice_area) / 2
    cx /= 3 * twice_area
    cy /= 3 * twice_area
    radius = max(math.hypot(x - cx, y - cy) for x, y in points)
    return area, cx, cy, radius


class RoadWayMapper(osmium.SimpleHandler):
    """Map each unambiguous graph node to its eligible OSM way and chainage."""

    def __init__(self, node_ids: np.ndarray, xy: np.ndarray,
                 node_way: np.ndarray, node_position: np.ndarray,
                 node_way_length: np.ndarray) -> None:
        super().__init__()
        self.node_ids, self.xy = node_ids, xy
        self.node_way, self.node_position = node_way, node_position
        self.node_way_length = node_way_length
        self.ways_seen = 0
        self.ways_used = 0

    def way(self, way: Any) -> None:
        self.ways_seen += 1
        tags = way.tags
        if tags.get("highway") not in HIGHWAYS:
            return
        allowed_access = {None, "yes", "permissive", "designated"}
        if any(tags.get(key) not in allowed_access for key in ("access", "vehicle", "motor_vehicle")):
            return
        # The runtime uses one shared origin/destination anchor. A one-way
        # chain cannot represent both directions, so reject it conservatively.
        if tags.get("oneway") in {"yes", "true", "1", "-1", "reverse"} or tags.get("junction") == "roundabout":
            return
        refs = np.fromiter((int(node.ref) for node in way.nodes), dtype=np.int64)
        if len(refs) < 2:
            return
        indices = np.searchsorted(self.node_ids, refs)
        if np.any(indices >= len(self.node_ids)):
            return
        if not np.array_equal(self.node_ids[indices], refs):
            return
        if not np.isfinite(self.xy[indices]).all():
            return

        coords = self.xy[indices]
        segment_lengths = np.hypot(np.diff(coords[:, 0]), np.diff(coords[:, 1]))
        positions = np.concatenate(([0.0], np.cumsum(segment_lengths)))
        way_id = int(way.id)
        for node_idx, position in zip(indices, positions, strict=True):
            node_idx = int(node_idx)
            existing = int(self.node_way[node_idx])
            if existing == 0:
                self.node_way[node_idx] = way_id
                self.node_position[node_idx] = position
                self.node_way_length[node_idx] = positions[-1]
            elif existing != way_id or abs(float(self.node_position[node_idx]) - float(position)) > 0.5:
                # Nodes shared by ways (intersections, carriageway joins, or
                # grade ambiguities) are not used for snapping or anchoring.
                self.node_way[node_idx] = -1
        self.ways_used += 1


class BuildingReader(osmium.SimpleHandler):
    def __init__(self, db: sqlite3.Connection, region_ring: list[tuple[float, float]]) -> None:
        super().__init__()
        self.db = db
        self.region_ring = region_ring
        self.count = 0

    def way(self, way: Any) -> None:
        if way.tags.get("building:part") is not None or not way.is_closed() or len(way.nodes) < 4:
            return
        points: list[tuple[float, float]] = []
        try:
            for node in way.nodes:
                if not node.location.valid():
                    return
                points.append(project(node.lon, node.lat))
        except (RuntimeError, ValueError):
            return
        area, cx, cy, radius = polygon_metrics(points)
        if area < 20.0 or radius <= 0 or not point_in_ring(cx, cy, self.region_ring):
            return
        street = way.tags.get("addr:street") or way.tags.get("addr:place") or ""
        number = way.tags.get("addr:housenumber") or ""
        prop = (f"address:{street.casefold()}:{number.casefold()}"
                if street and number else f"building:{int(way.id)}")
        self.db.execute(
            "INSERT OR IGNORE INTO buildings(id,prop,area,cx,cy,radius,polygon) VALUES(?,?,?,?,?,?,?)",
            (int(way.id), prop, area, cx, cy, radius,
             json.dumps(points, separators=(",", ":"))),
        )
        self.count += 1
        if self.count % 5000 == 0:
            self.db.commit()


def union_length(positions: list[float], road_length: float) -> float:
    intervals = sorted((max(0.0, p - PROPERTY_ROAD_RADIUS_M),
                        min(road_length, p + PROPERTY_ROAD_RADIUS_M)) for p in set(positions))
    if not intervals:
        return 0.0
    total = 0.0
    left, right = intervals[0]
    for next_left, next_right in intervals[1:]:
        if next_left <= right:
            right = max(right, next_right)
        else:
            total += right - left
            left, right = next_left, next_right
    return total + right - left


def rasterize(db: sqlite3.Connection, output: Path,
              bounds: tuple[float, float, float, float],
              region_ring: list[tuple[float, float]], cell_size: float) -> tuple[int, int, int]:
    min_x, min_y, max_x, max_y = bounds
    cols = math.ceil((max_x - min_x) / cell_size)
    rows = math.ceil((max_y - min_y) / cell_size)
    output.parent.mkdir(parents=True, exist_ok=True)
    raster = np.lib.format.open_memmap(output, mode="w+", dtype="<u8", shape=(rows, cols))

    query = """
        SELECT b.id,b.polygon,a.node_id FROM buildings b
        JOIN assignments a ON a.building_id=b.id ORDER BY b.id
    """
    for _, polygon_json, anchor in db.execute(query):
        points = [(float(x), float(y)) for x, y in json.loads(polygon_json)]
        ys = [point[1] for point in points]
        row0 = max(0, int((max_y - max(ys)) // cell_size) - 1)
        row1 = min(rows, int((max_y - min(ys)) // cell_size) + 2)
        for row in range(row0, row1):
            y = max_y - (row + 0.5) * cell_size
            building_intervals = scanline_intervals(points, y)
            region_intervals = scanline_intervals(region_ring, y)
            for b_left, b_right in building_intervals:
                for r_left, r_right in region_intervals:
                    left, right = max(b_left, r_left), min(b_right, r_right)
                    if right <= left:
                        continue
                    col0 = max(0, math.ceil((left - min_x) / cell_size - 0.5))
                    col1 = min(cols, math.ceil((right - min_x) / cell_size - 0.5))
                    if col1 <= col0:
                        continue
                    cells = raster[row, col0:col1]
                    cells[(cells != 0) & (cells != anchor) & (cells != CONFLICT)] = CONFLICT
                    cells[cells == 0] = anchor

    raster.flush()
    cell_counts: dict[int, int] = {}
    block_rows = 64
    for row0 in range(0, rows, block_rows):
        block = raster[row0:row0 + block_rows]
        block[block == CONFLICT] = 0
        ids, counts = np.unique(block[block != 0], return_counts=True)
        for node_id, count in zip(ids, counts, strict=True):
            key = int(node_id)
            cell_counts[key] = cell_counts.get(key, 0) + int(count)
    invalid = {node_id for node_id, count in cell_counts.items()
               if count * cell_size * cell_size < MIN_AREA_M2}
    if invalid:
        invalid_ids = np.fromiter(invalid, dtype=np.uint64)
        for row0 in range(0, rows, block_rows):
            block = raster[row0:row0 + block_rows]
            block[np.isin(block, invalid_ids)] = 0
    raster.flush()
    return rows, cols, len(cell_counts) - len(invalid)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pbf", type=Path, required=True, help="Geofabrik PBF extract")
    parser.add_argument("--shape", type=Path, default=Path(__file__).with_name("shape.geojson"))
    parser.add_argument("--graph-cache", type=Path, required=True,
                        help="Existing graph .osm_cache containing node_ids.npy and node_coords.npy")
    parser.add_argument("--output", type=Path, default=Path("geoencoder.npy"))
    parser.add_argument("--workdir", type=Path, help="Keep intermediate files in this directory")
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args()

    for name in ("node_ids", "node_coords"):
        path = args.graph_cache / f"{name}.npy"
        if not path.is_file():
            raise SystemExit(f"Missing graph array: {path}")
    if not args.pbf.is_file():
        raise SystemExit(f"PBF not found: {args.pbf}")
    started = time.monotonic()
    remove_workdir = args.workdir is None and not args.keep_work
    work = args.workdir or Path(tempfile.mkdtemp(prefix="osm15-"))
    work.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(work / "properties.sqlite3")
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA cache_size=-32768")
    db.executescript("""
        CREATE TABLE buildings(
            id INTEGER PRIMARY KEY, prop TEXT NOT NULL, area REAL NOT NULL,
            cx REAL NOT NULL, cy REAL NOT NULL, radius REAL NOT NULL,
            polygon TEXT NOT NULL, node_idx INTEGER, road_id INTEGER,
            position REAL, snap REAL, tile INTEGER
        );
        CREATE INDEX building_prop ON buildings(prop);
        CREATE TABLE assignments(building_id INTEGER PRIMARY KEY, prop TEXT NOT NULL, node_id INTEGER NOT NULL);
        CREATE TABLE anchors(node_id INTEGER PRIMARY KEY, properties INTEGER,
            area_m2 REAL, road_m REAL, max_displacement_m REAL);
    """)

    node_ids = np.load(args.graph_cache / "node_ids.npy", mmap_mode="r", allow_pickle=False)
    node_coords = np.load(args.graph_cache / "node_coords.npy", mmap_mode="r", allow_pickle=False)
    if node_ids.ndim != 1 or node_coords.shape != (len(node_ids), 2):
        raise SystemExit("node_ids.npy and node_coords.npy have inconsistent shapes")

    # Reuse the graph's stored coordinates. Only compact way-membership and
    # chainage vectors are allocated; no replacement graph or node database.
    xy = project_array(node_coords)
    node_way = np.zeros(len(node_ids), dtype=np.int64)
    node_position = np.zeros(len(node_ids), dtype=np.float32)
    node_way_length = np.zeros(len(node_ids), dtype=np.float32)
    road_mapper = RoadWayMapper(node_ids, xy, node_way, node_position, node_way_length)
    # Stream the source directly; OSM ways refer to IDs already in the graph.
    # No clipped/filtered duplicate PBF or second graph database is created.
    road_mapper.apply_file(str(args.pbf), locations=False)
    eligible_nodes = np.flatnonzero(node_way > 0)
    if not len(eligible_nodes):
        raise SystemExit("No unambiguous two-way graph nodes matched eligible OSM roads")
    tree = cKDTree(xy[eligible_nodes], compact_nodes=True, balanced_tree=True)
    print(f"Graph nodes={len(node_ids):,}; OSM road ways={road_mapper.ways_used:,}; "
          f"eligible nodes={len(eligible_nodes):,}", flush=True)

    _, region_ring = load_region(args.shape, CELL_SIZE_M)
    building_reader = BuildingReader(db, region_ring)
    building_reader.apply_file(str(args.pbf), locations=True,
                               idx=f"sparse_file_array,{work / 'building-nodes.idx'}")
    db.commit()
    print(f"Building ways parsed={building_reader.count:,}", flush=True)

    cursor = db.execute("SELECT id,cx,cy FROM buildings ORDER BY id")
    updates: list[tuple[int, int, float, float, int, int]] = []
    while batch := cursor.fetchmany(2048):
        query = np.asarray([(row[1], row[2]) for row in batch], dtype=np.float64)
        distances, local = tree.query(query, k=8, distance_upper_bound=MAX_SNAP_M, workers=1)
        if distances.ndim == 1:
            distances, local = distances[:, None], local[:, None]
        for row, dists, candidates in zip(batch, distances, local, strict=True):
            valid = [(float(d), int(eligible_nodes[int(i)]))
                     for d, i in zip(dists, candidates, strict=True)
                     if np.isfinite(d) and int(i) < len(eligible_nodes)]
            if not valid:
                continue
            snap, node_idx = valid[0]
            way_id = int(node_way[node_idx])
            # If a different road way is nearly as close, access is ambiguous.
            if any(int(node_way[idx]) != way_id and distance - snap < 8.0
                   for distance, idx in valid[1:]):
                continue
            position = float(node_position[node_idx])
            updates.append((node_idx, way_id, position, snap,
                            math.floor(position / ROAD_TILE_M), int(row[0])))
        if len(updates) >= 2048:
            db.executemany("UPDATE buildings SET node_idx=?,road_id=?,position=?,snap=?,tile=? WHERE id=?", updates)
            db.commit()
            updates.clear()
    if updates:
        db.executemany("UPDATE buildings SET node_idx=?,road_id=?,position=?,snap=?,tile=? WHERE id=?", updates)
        db.commit()
    db.execute("CREATE INDEX building_road_position ON buildings(road_id,position)")
    db.execute("CREATE INDEX building_tile ON buildings(road_id,tile,node_idx)")
    db.commit()

    # Pick a common existing graph node in each occupied 100 m section of a
    # single OSM way. Greedy assignment considers high-support candidates first.
    db.execute("""
        CREATE TEMP TABLE candidates(node_idx INTEGER PRIMARY KEY, road_id INTEGER,
                                     position REAL, support INTEGER)
    """)
    db.execute("""
        INSERT INTO candidates
        SELECT node_idx,road_id,position,n FROM (
            SELECT node_idx,road_id,position,COUNT(*) AS n,
                   ROW_NUMBER() OVER(PARTITION BY road_id,tile ORDER BY COUNT(*) DESC,node_idx) AS rank
            FROM buildings WHERE node_idx IS NOT NULL
            GROUP BY road_id,tile,node_idx
        ) WHERE rank=1
    """)
    db.commit()
    selected_nodes: set[int] = set()
    candidate_count = int(db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
    approved = 0
    query_candidates = db.execute("SELECT node_idx,road_id,position FROM candidates ORDER BY support DESC,road_id,position")
    for ordinal, (anchor_idx, road_id, anchor_position) in enumerate(query_candidates, 1):
        anchor_idx, road_id = int(anchor_idx), int(road_id)
        if anchor_idx in selected_nodes:
            continue
        max_center_distance = MAX_DISPLACEMENT_M
        group = db.execute("""
            SELECT b.prop,SUM(b.area),MAX(ABS(b.position-?)+b.snap+b.radius)
            FROM buildings b
            WHERE b.road_id=? AND b.prop NOT IN (SELECT prop FROM assignments)
              AND ABS(b.position-?)+b.snap+b.radius<=?
            GROUP BY b.prop ORDER BY b.prop
        """, (anchor_position, road_id, anchor_position, max_center_distance)).fetchall()
        if len(group) < MIN_PROPERTIES:
            continue
        coverage_area = sum(float(row[1]) for row in group)
        if coverage_area < MIN_AREA_M2:
            continue
        if max(float(row[1]) for row in group) > coverage_area * 0.5:
            continue
        prop_keys = [row[0] for row in group]
        placeholders = ",".join("?" for _ in prop_keys)
        positions = [float(row[0]) for row in db.execute(
            f"""SELECT DISTINCT position FROM buildings
                WHERE road_id=? AND prop IN ({placeholders})
                  AND prop NOT IN (SELECT prop FROM assignments)
                  AND ABS(position-?)+snap+radius<=?""",
            (road_id, *prop_keys, anchor_position, max_center_distance),
        )]
        way_length = float(node_way_length[anchor_idx])
        # Coverage is the union of short, unique road intervals around each
        # represented property access; repeated buildings at one address count
        # once in the interval union.
        road_coverage = union_length(positions, way_length)
        if road_coverage < MIN_ROAD_M:
            continue
        max_displacement = max(float(row[2]) for row in group)
        node_id = int(node_ids[anchor_idx])
        db.executemany("""
            INSERT OR IGNORE INTO assignments(building_id,prop,node_id)
            SELECT id,prop,? FROM buildings
            WHERE road_id=? AND prop=?
              AND ABS(position-?)+snap+radius<=?
              AND prop NOT IN (SELECT prop FROM assignments)
        """, ((node_id, road_id, prop, anchor_position, max_center_distance)
              for prop in prop_keys))
        db.execute("INSERT OR REPLACE INTO anchors VALUES(?,?,?,?,?)",
                   (node_id, len(prop_keys), coverage_area, road_coverage, max_displacement))
        db.commit()
        selected_nodes.add(anchor_idx)
        approved += 1
        if ordinal % 5000 == 0:
            print(f"Candidate anchors {ordinal:,}/{candidate_count:,}; approved={approved:,}", flush=True)

    bounds, region_ring = load_region(args.shape, CELL_SIZE_M)
    rows, cols, final_anchors = rasterize(db, args.output, bounds, region_ring, CELL_SIZE_M)
    metadata = {
        "format": "turin-geoencoder-npy-v1", "dtype": "uint64", "shape": [rows, cols],
        "epsg": 3857, "min_x": bounds[0], "max_y": bounds[3], "cell_size_m": CELL_SIZE_M,
        "source_pbf": args.pbf.name, "graph_cache": str(args.graph_cache),
        "candidate_anchors": candidate_count, "approved_anchors": final_anchors,
        "privacy_policy": {"minimum_distinct_properties": MIN_PROPERTIES,
                           "minimum_coverage_area_m2": MIN_AREA_M2,
                           "minimum_road_coverage_m": MIN_ROAD_M,
                           "maximum_network_displacement_m": MAX_DISPLACEMENT_M},
        "limitations": ["Building/address records in OSM are incomplete; building IDs are used as a property heuristic where addresses are absent.",
                        "Only mutually compatible locations on one bidirectional OSM way are grouped.",
                        "The graph image may come from a different OSM snapshot than the downloaded PBF.",
                        "No formal anonymity guarantee."],
    }
    args.output.with_suffix(args.output.suffix + ".json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(json.dumps({"dataset": str(args.output), "size_bytes": args.output.stat().st_size,
                      "grid_shape": [rows, cols], "candidate_anchors": candidate_count,
                      "approved_anchors": final_anchors,
                      "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                      "elapsed_seconds": round(time.monotonic() - started, 1)}, indent=2), flush=True)
    db.close()
    if remove_workdir:
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
