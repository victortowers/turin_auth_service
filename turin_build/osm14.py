"""build_graph_streaming.py — streaming PBF parser for state-level files.

No OSMnx, no NetworkX.  Streams the PBF once with pyosmium, builds a
compressed sparse-row (CSR) adjacency matrix with scipy.

Pipeline:
  1. pyosmium streams ways tagged highway=*, collects node IDs + edges
  1b. pyosmium streams type=restriction relations and their member ways
  2. Optional second pass: collect lat/lon for referenced nodes
  3. scipy.sparse.csr_matrix  →  disk via npz

Dependencies:
  pip install pyosmium scipy numpy

Output files (in <pbf_dir>/.osm_cache/):
  adjacency.npz   — scipy CSR adjacency matrix (float32, unweighted)
  node_ids.npy    — int64 array mapping matrix row → original OSM node ID
  node_coords.npy — float32 (N,2) lat/lon (if --with-coords)
  restrictions.npz — forbidden/only turn edge pairs from type=restriction relations
  landmark_dist_u16_k{k}.npy — (k, N) uint16 ALT landmark distances
  landmark_nodes_k{k}.npy    — (k,) landmark node row indices
"""
import sys
import time
from pathlib import Path

import numpy as np
import osmium
from scipy import sparse

HIGHWAY_CODES = {
    "motorway": 0,
    "motorway_link": 1,
    "trunk": 2,
    "trunk_link": 3,
    "primary": 4,
    "primary_link": 5,
    "secondary": 6,
    "secondary_link": 7,
    "tertiary": 8,
    "tertiary_link": 9,
    "residential": 10,
    "unclassified": 11,
    "service": 12,
    "living_street": 13,
    "road": 14,
    "driveway": 15,
}

HIGHWAY_UNKNOWN = 16

HIGHWAY_SPEED_KMH = np.array([
    95,  # motorway
    60,  # motorway_link
    60,  # trunk
    55,  # trunk_link
    50,  # primary
    35,  # primary_link
    45,  # secondary
    30,  # secondary_link
    30,  # tertiary
    25,  # tertiary_link
    25,  # residential
    30,  # unclassified
    10,  # service
    20,  # living_street
    20,  # road
    7,   # driveway
    0.0001,   # Unknown Type
], dtype=np.float32)

# Turn restrictions that apply to cars. Time-dependent (restriction:conditional),
# vehicle-specific (restriction:hgv/bus/...) and non-turn values are ignored.
STANDARD_RESTRICTIONS = {
    "no_left_turn", "no_right_turn", "no_straight_on", "no_u_turn",
    "only_left_turn", "only_right_turn", "only_straight_on", "only_u_turn",
}

# Access values that are allowed only as a fallback when no unrestricted route
# exists (e.g. gated communities tagged access=destination, private roads).
FALLBACK_ACCESS = {"private", "destination"}
ACCESS_KEYS = ("access", "vehicle", "motor_vehicle", "motorcar")

# ─── Streaming handler ───────────────────────────────────────────────

class HighwayHandler(osmium.SimpleHandler):
    """Collect highway ways → directed edges (node_id pairs)."""

    def __init__(self):
        super().__init__()
        self.way_count = 0
        self.edge_count = 0
        self.node_ids: set[int] = set()
        self.edges_from: list[int] = []
        self.edges_highway: list[str] = []
        self.edges_to: list[int] = []
        self.edges_speed: list[float | None] = []
        self.edges_restricted: list[int] = []
        self.restrictions: list[tuple[int, int, int, str]] = []

    def parse_maxspeed(self, value):
        if not value:
            return None

        value = value.strip().lower()
        if value.endswith("mph"):
            try:
                return float(value[:-3].strip()) * 1.609344
            except ValueError:
                return None

        if value.endswith("km/h"):
            try:
                return float(value[:-4].strip())
            except ValueError:
                return None

        if value.endswith("kph"):
            try:
                return float(value[:-3].strip())
            except ValueError:
                return None

        try:
             return float(value)
        except ValueError:
             return None

    def way(self, w):
        highway = w.tags.get("highway")
        if highway is None: return
        self.way_count += 1

        highway = w.tags.get("highway")
        if highway is None:
            return

        restricted = int(any(w.tags.get(key) in FALLBACK_ACCESS for key in ACCESS_KEYS))

        maxspeed = self.parse_maxspeed(w.tags.get("maxspeed"))

        # Collect ordered node references for this way
        refs: list[int] = []
        for node in w.nodes:
            refs.append(node.ref)

        if len(refs) < 2:
            return

        # Every consecutive pair is a directed edge
        oneway = w.tags.get("oneway")
        junction = w.tags.get("junction")

        if oneway in ("-1", "reverse"):
            refs.reverse()

        is_bidirectional = (
            oneway not in ("yes", "true", "1", "-1", "reverse")
            and junction != "roundabout"
        )

        for i in range(len(refs) - 1):
            a = refs[i]
            b = refs[i + 1]

            if a == b:
                continue

            self.node_ids.add(a)
            self.node_ids.add(b)

            self.edges_from.append(a)
            self.edges_to.append(b)
            self.edges_highway.append(highway)
            self.edges_speed.append(maxspeed)
            self.edges_restricted.append(restricted)
            self.edge_count += 1

            if is_bidirectional:
                self.edges_from.append(b)
                self.edges_to.append(a)
                self.edges_highway.append(highway)
                self.edges_speed.append(maxspeed)
                self.edges_restricted.append(restricted)
                self.edge_count += 1

    def relation(self, r):
        """Collect car-applicable turn restrictions (via-node only)."""
        tags = {t.k: t.v for t in r.tags}
        if tags.get("type") != "restriction":
            return
        value = (
            tags.get("restriction")
            or tags.get("restriction:motorcar")
            or tags.get("restriction:motor_vehicle")
        )
        if value not in STANDARD_RESTRICTIONS:
            return
        if "except" in tags:
            excepted = {x.strip() for x in tags["except"].split(";")}
            if excepted & {"motorcar", "motor_vehicle", "vehicle"}:
                return
        from_way = via_node = to_way = None
        for m in r.members:
            if m.role == "from" and m.type == "w":
                from_way = m.ref
            elif m.role == "via" and m.type == "n":
                via_node = m.ref
            elif m.role == "to" and m.type == "w":
                to_way = m.ref
        if from_way and via_node and to_way:
            self.restrictions.append((from_way, via_node, to_way, value))

class CoordHandler(osmium.SimpleHandler):
    """Second pass: collect lat/lon for every node we care about.

    Only called if --with-coords is set.
    """

    def __init__(self, node_ids_array, coords_array):
            """
            node_ids_array: sorted numpy int64 array of node IDs
            coords_array:   pre-allocated float32 (N, 2) array, filled with NaN
            """
            super().__init__()
            self.node_ids = node_ids_array
            self.coords = coords_array
            self.found = 0

    def node(self, n):
        nid = n.id
        # Binary search to find row index
        idx = np.searchsorted(self.node_ids, nid)
        if idx >= len(self.node_ids) or self.node_ids[idx] != nid:
            return  # not a node we need
        loc = n.location
        if not loc.valid():
            return
        self.coords[idx, 0] = loc.lat
        self.coords[idx, 1] = loc.lon
        self.found += 1

    def as_arrays(self):
        """Return lookup dict: node_id → (lat, lon)."""
        lookup = dict(zip(self._ids, zip(self._lats, self._lons)))
        return lookup


class WayNodesHandler(osmium.SimpleHandler):
    """Collect the ordered node list for a set of way IDs."""

    def __init__(self, wanted: set[int]):
        super().__init__()
        self.wanted = wanted
        self.nodes: dict[int, list[int]] = {}

    def way(self, w):
        if w.id in self.wanted:
            self.nodes[w.id] = [n.ref for n in w.nodes]


def map_restrictions(restrictions, way_nodes, node_to_idx, indptr, indices):
    """Resolve OSM turn restrictions to forbidden/allowed edge pairs.

    Returns (forbidden, only, mapped, skipped). ``forbidden`` maps an incoming
    edge index to a set of forbidden outgoing edge indices; ``only`` maps an
    incoming edge index to the set of outgoing edges that are allowed.
    """
    forbidden: dict[int, set[int]] = {}
    only: dict[int, set[int]] = {}
    mapped = skipped = 0

    def edge_index(u_pos: int, v_pos: int):
        for ei in range(int(indptr[u_pos]), int(indptr[u_pos + 1])):
            if int(indices[ei]) == v_pos:
                return ei
        return None

    for from_way, via_node, to_way, value in restrictions:
        from_nodes = way_nodes.get(from_way)
        to_nodes = way_nodes.get(to_way)
        if not from_nodes or not to_nodes:
            skipped += 1
            continue
        if via_node not in from_nodes or via_node not in to_nodes:
            skipped += 1
            continue
        via_pos = node_to_idx.get(via_node)
        if via_pos is None:
            skipped += 1
            continue

        # Each entry is (edge_index, neighbour_pos) so U-turns can be matched
        # to the edge that goes back to the same neighbour.
        in_edges = []
        for i, n in enumerate(from_nodes):
            if n == via_node:
                for j in (i - 1, i + 1):
                    if 0 <= j < len(from_nodes):
                        npos = node_to_idx.get(from_nodes[j])
                        if npos is not None:
                            e = edge_index(npos, via_pos)
                            if e is not None:
                                in_edges.append((e, npos))
        out_edges = []
        for i, n in enumerate(to_nodes):
            if n == via_node:
                for j in (i - 1, i + 1):
                    if 0 <= j < len(to_nodes):
                        npos = node_to_idx.get(to_nodes[j])
                        if npos is not None:
                            e = edge_index(via_pos, npos)
                            if e is not None:
                                out_edges.append((e, npos))
        if not in_edges or not out_edges:
            skipped += 1
            continue

        mapped += 1
        if value in ("no_u_turn", "only_u_turn") and from_way == to_way:
            # Same way on both sides: only the edge back to the incoming
            # neighbour is a U-turn; continuing straight stays allowed.
            for ie, in_npos in in_edges:
                matching = {oe for oe, out_npos in out_edges if out_npos == in_npos}
                if not matching:
                    continue
                if value == "no_u_turn":
                    forbidden.setdefault(ie, set()).update(matching)
                elif ie in only:
                    only[ie] &= matching
                else:
                    only[ie] = matching
        elif value.startswith("no_"):
            out_set = {oe for oe, _ in out_edges}
            for ie, _ in in_edges:
                forbidden.setdefault(ie, set()).update(out_set)
        else:  # only_*
            out_set = {oe for oe, _ in out_edges}
            for ie, _ in in_edges:
                if ie in only:
                    only[ie] &= out_set
                else:
                    only[ie] = out_set

    return forbidden, only, mapped, skipped


# ─── ALT landmarks ───────────────────────────────────────────────────

LANDMARK_SCALE = 2  # seconds per uint16 unit; runtime subtracts one unit so the bound stays admissible
LANDMARK_INF = 65535


def _select_landmarks(coords: np.ndarray, candidates: np.ndarray, k: int, seed: int = 0) -> np.ndarray:
    """Farthest-point sampling over up to 20k candidate nodes."""
    rng = np.random.default_rng(seed)
    sample = rng.choice(candidates, size=min(20000, len(candidates)), replace=False)
    pts = coords[sample]
    center = pts.mean(axis=0)
    first = int(np.argmin(((pts - center) ** 2).sum(axis=1)))
    chosen = [first]
    min_d = ((pts - pts[first]) ** 2).sum(axis=1)
    for _ in range(k - 1):
        nxt = int(np.argmax(min_d))
        chosen.append(nxt)
        d = ((pts - pts[nxt]) ** 2).sum(axis=1)
        min_d = np.minimum(min_d, d)
    return sample[chosen]


def build_landmarks_u16(adj, coords: np.ndarray, node_ids: np.ndarray, k: int = 12, seed: int = 0):
    """Build the quantized ALT landmark table for a weighted CSR graph.

    Distances are floor(d / LANDMARK_SCALE) in uint16; unreachable nodes are
    LANDMARK_INF. The runtime subtracts one unit of LANDMARK_SCALE before
    multiplying by the scale, keeping the heuristic admissible.
    """
    from scipy.sparse.csgraph import connected_components, dijkstra

    N = len(node_ids)
    g = sparse.csr_matrix(
        (adj.data.astype(np.float64), adj.indices, adj.indptr), shape=adj.shape
    )

    _, labels = connected_components(g, directed=False)
    main_mask = labels == int(np.bincount(labels).argmax())
    out_deg = np.diff(adj.indptr)
    candidates = np.nonzero((out_deg > 0) & main_mask)[0]
    if len(candidates) == 0:
        raise ValueError("graph has no nodes with outgoing edges for landmark selection")
    lm_nodes = _select_landmarks(coords, candidates, k, seed)

    dist_table = np.empty((k, N), dtype=np.uint16)
    for i, lm in enumerate(lm_nodes):
        t0 = time.time()
        d = dijkstra(g, directed=True, indices=int(lm), return_predecessors=False)
        q = np.floor(d / LANDMARK_SCALE)
        q[~np.isfinite(q)] = LANDMARK_INF
        np.clip(q, 0, LANDMARK_INF, out=q)
        dist_table[i] = q.astype(np.uint16)
        print(
            f"    landmark {i + 1}/{k}: node {int(lm)} (OSM {int(node_ids[lm])}), "
            f"finite {int(np.isfinite(d).sum()):,}, {time.time() - t0:.2f}s"
        )
    return lm_nodes, dist_table


# ─── Core builder ────────────────────────────────────────────────────

def build_graph_streaming(pbf_path: Path, with_coords: bool = False, landmark_k: int = 12):
    cache_dir = pbf_path.parent / ".osm_cache"
    cache_dir.mkdir(exist_ok=True)

    # ── Pass 1: stream ways ──
    print("Pass 1/3: Streaming PBF (ways)...")
    t0 = time.time()
    handler = HighwayHandler()
    handler.apply_file(str(pbf_path), locations=False)
    t1 = time.time()

    print(f"    Ways:        {handler.way_count:>12,}")
    print(f"    Directed edges: {handler.edge_count:>12,}")
    print(f"    Unique nodes:   {len(handler.node_ids):>12,}")
    print(f"    Parsed in {t1 - t0:.1f}s")

    # ── Pass 1b: node sequences for ways referenced by turn restrictions ──
    wanted_ways = set()
    for from_way, _via, to_way, _value in handler.restrictions:
        wanted_ways.add(from_way)
        wanted_ways.add(to_way)
    way_nodes: dict[int, list[int]] = {}
    if wanted_ways:
        print(f"Pass 1b: collecting node sequences for {len(wanted_ways):,} restriction ways...")
        t1b = time.time()
        way_nodes_handler = WayNodesHandler(wanted_ways)
        way_nodes_handler.apply_file(str(pbf_path), locations=False)
        way_nodes = way_nodes_handler.nodes
        print(f"    Found {len(way_nodes):,} / {len(wanted_ways):,} ways in {time.time() - t1b:.1f}s")

    # ── Build adjacency matrix ──
    print("Pass 2/3: Building CSR adjacency matrix...")
    t2 = time.time()

    # Map original OSM node IDs → dense 0..N-1
    node_list = np.array(sorted(handler.node_ids), dtype=np.int64)
    node_to_idx = {nid: i for i, nid in enumerate(node_list)}
    N = len(node_list)

    rows = np.array([node_to_idx[n] for n in handler.edges_from], dtype=np.int32)
    cols = np.array([node_to_idx[n] for n in handler.edges_to],   dtype=np.int32)

    highway_codes = np.array(
        [HIGHWAY_CODES.get(h, HIGHWAY_UNKNOWN)
         for h in handler.edges_highway],
        dtype=np.uint8
    )

    edge_speeds = np.array([
        speed if speed is not None
        else HIGHWAY_SPEED_KMH[HIGHWAY_CODES.get(h, HIGHWAY_UNKNOWN)]
        for speed, h in zip(handler.edges_speed, handler.edges_highway)
    ], dtype=np.float32)
    raw_restricted = np.array(handler.edges_restricted, dtype=np.uint8)

    # Deduplicate edges while preserving highway type, speed, and access flag.
    edge_map = {}
    for r, c, highway, speed, restricted in zip(rows, cols, highway_codes, edge_speeds, raw_restricted):
        key = (int(r), int(c))
        if key not in edge_map:
            edge_map[key] = (highway, speed, restricted)

    unique_rows = np.fromiter((r for r, _ in edge_map), dtype=np.int32)
    unique_cols = np.fromiter((c for _, c in edge_map), dtype=np.int32)
    unique_highway = np.fromiter((h for h, _, _ in edge_map.values()), dtype=np.uint8)
    unique_speed = np.fromiter((s for _, s, _ in edge_map.values()), dtype=np.float32)
    unique_restricted = np.fromiter((r for _, _, r in edge_map.values()), dtype=np.uint8)

    # Build CSR with speed as data so scipy reorders it into CSR order.
    adj = sparse.csr_matrix(
        (unique_speed, (unique_rows, unique_cols)),
        shape=(N, N),
    )
    adj.sort_indices()

    # Reorder highway codes identically (same sparsity pattern).
    adj_highway = sparse.csr_matrix(
        (unique_highway, (unique_rows, unique_cols)),
        shape=(N, N),
    )
    adj_highway.sort_indices()
    edge_highway = adj_highway.data.astype(np.uint8)

    # Reorder fallback-access flags identically (same sparsity pattern).
    adj_restricted = sparse.csr_matrix(
        (unique_restricted, (unique_rows, unique_cols)),
        shape=(N, N),
    )
    adj_restricted.sort_indices()
    edge_restricted = adj_restricted.data.astype(np.uint8)

    # Speeds are now aligned 1:1 with adj.data / adj.indices.
    csr_speeds = adj.data.astype(np.float32).copy()
    adj.data[:] = 1.0  # unweighted adjacency unless --with-coords overwrites it

    print(f"    Matrix: {N:,} × {N:,}, {adj.nnz:,} stored entries")
    print(f"    Built in {time.time() - t2:.1f}s")

    # ── Resolve turn restrictions to edge pairs ──
    forbidden, only, mapped, skipped = map_restrictions(
        handler.restrictions, way_nodes, node_to_idx, adj.indptr, adj.indices
    )
    print(
        f"    Turn restrictions: {len(handler.restrictions):,} parsed, "
        f"{mapped:,} mapped, {skipped:,} skipped"
    )

    # ── Pass 3 (optional): collect coordinates ──
    coords_array = None
    edge_data = None
    if with_coords:
        print("Pass 3/3: Streaming PBF (node coordinates)...")
        t3 = time.time()

        # Pre-allocate coords array with NaN (missing nodes stay NaN)
        coords_array = np.full((N, 2), np.nan, dtype=np.float32)

        coord_handler = CoordHandler(node_list, coords_array)
        coord_handler.apply_file(str(pbf_path), locations=True)

        missing = N - coord_handler.found
        print(f"    Coords found: {coord_handler.found:,} / {N:,}")
        if missing:
            print(f"    Missing:      {missing:,}")
        print(f"    Parsed in {time.time() - t3:.1f}s")

        ## New calculation: substitution of weights
        print("Computing Haversine Distances, please wait...")
        t_dist = time.time()
        import math

        new_data = np.zeros(len(adj.data), dtype=np.float32)
        edge_data = np.zeros(len(adj.data), dtype=np.float32)

        for u in range(N):
            row_start = adj.indptr[u]
            row_end   = adj.indptr[u + 1]
            # Convert source node on the fly
            lat1 = math.radians(float(coords_array[u, 0]))
            lon1 = math.radians(float(coords_array[u, 1]))
            cos1 = math.cos(lat1)
            for i in range(row_start, row_end):
                v = adj.indices[i]
                lat2 = math.radians(float(coords_array[v, 0]))
                lon2 = math.radians(float(coords_array[v, 1]))
                dlat = lat2 - lat1
                dlon = lon2 - lon1
                a = (math.sin(dlat/2)**2 +
                     cos1 * math.cos(lat2) * math.sin(dlon/2)**2)
                new_data[i] = 2 * 6371 * math.asin(math.sqrt(a))

                speed = csr_speeds[i]          # aligned with edge (u -> v)

                edge_data[i] = (new_data[i] / speed) * 3600

        adj.data = edge_data.astype(np.float32)
        print(f"    Computed {len(new_data):,} edge distances in {time.time() - t_dist:.1f}s")

    else:
        print("Pass 3/3: (skipped — use --with-coords to include lat/lon)")

    # ── Save ──
    print("Saving...")
    t4 = time.time()
    adj_csr = adj.tocsr()

    np.save(cache_dir / "data.npy",         adj_csr.data.astype(np.float32))
    np.save(cache_dir / "indices.npy",      adj_csr.indices.astype(np.int32))
    np.save(cache_dir / "indptr.npy",       adj_csr.indptr.astype(np.int32))
    np.save(cache_dir / "shape.npy",        np.array(adj_csr.shape, dtype=np.int32))

    np.save(cache_dir / "edge_highway.npy", edge_highway.astype(np.float32))
    np.save(cache_dir / "edge_speed.npy",   csr_speeds.astype(np.float32))
    np.save(cache_dir / "restricted.npy",   edge_restricted.astype(np.uint8))
    if edge_data is not None:
        np.save(cache_dir / "edge_eta.npy", edge_data.astype(np.float32))
    np.save(cache_dir / "node_ids.npy",     node_list)

    forbidden_in = np.fromiter((ie for ie, outs in forbidden.items() for _ in outs), dtype=np.int32)
    forbidden_out = np.fromiter((oe for outs in forbidden.values() for oe in outs), dtype=np.int32)
    only_in = np.fromiter((ie for ie, outs in only.items() for _ in outs), dtype=np.int32)
    only_out = np.fromiter((oe for outs in only.values() for oe in outs), dtype=np.int32)
    np.savez(
        cache_dir / "restrictions.npz",
        forbidden_in=forbidden_in,
        forbidden_out=forbidden_out,
        only_in=only_in,
        only_out=only_out,
    )
    print(f"    restrictions.npz  {len(forbidden_in):,} forbidden pairs, {len(only_in):,} only pairs")

    if coords_array is not None:
        np.save(cache_dir / "node_coords.npy", coords_array)

    # Release build-time structures before the landmark Dijkstras (they can be large).
    del handler, way_nodes, node_to_idx, edge_map
    del rows, cols, highway_codes, edge_speeds, raw_restricted
    del unique_rows, unique_cols, unique_highway, unique_speed, unique_restricted
    del adj_highway, adj_restricted, csr_speeds, forbidden, only
    del edge_restricted, edge_highway
    if coords_array is not None:
        del coord_handler, new_data, edge_data

    if landmark_k > 0 and coords_array is not None:
        print(f"Pass 4: Building ALT landmarks (k={landmark_k})...")
        t_lm = time.time()
        lm_nodes, lm_dist = build_landmarks_u16(adj_csr, coords_array, node_list, k=landmark_k)
        dist_path = cache_dir / f"landmark_dist_u16_k{landmark_k}.npy"
        nodes_path = cache_dir / f"landmark_nodes_k{landmark_k}.npy"
        np.save(dist_path, lm_dist)
        np.save(nodes_path, lm_nodes)
        print(f"    {dist_path.name}  {lm_dist.nbytes / 1e6:.1f} MB")
        print(f"    landmarks: {[int(node_list[n]) for n in lm_nodes]}")
        print(f"    Built in {time.time() - t_lm:.1f}s")
    elif landmark_k > 0:
        print("Skipping ALT landmarks (requires --with-coords).")

    data_mb = (cache_dir / "data.npy").stat().st_size / 1e6
    indices_mb = (cache_dir / "indices.npy").stat().st_size / 1e6
    indptr_mb = (cache_dir / "indptr.npy").stat().st_size / 1e6
    shape_mb = (cache_dir / "shape.npy").stat().st_size / 1e6
    ids_mb = (cache_dir / "node_ids.npy").stat().st_size / 1e6
    edge_mb = (cache_dir / "edge_highway.npy").stat().st_size / 1e6

    print(f"        data.npy  {data_mb:>8.1f} MB")
    print(f"     indices.npy  {indices_mb:>8.1f} MB")
    print(f"      indptr.npy  {indptr_mb:>8.1f} MB")
    print(f"       shape.npy  {shape_mb:>8.1f} MB")
    print(f"    node_ids.npy  {ids_mb:>8.1f} MB")
    print(f"edge_highway.npy  {edge_mb:>8.1f} MB")
    if coords_array is not None:
        coords_mb = (cache_dir / "node_coords.npy").stat().st_size / 1e6
        print(f" node_coords.npy   {coords_mb:>7.1f} MB")
    print(f"    Saved in {time.time() - t4:.1f}s")

    print(f"\nTotal: {time.time() - t0:.1f}s")
    return adj, node_list, coords_array


# ─── CLI ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build road graph from PBF (streaming)")
    parser.add_argument("pbf", help="Input .osm.pbf file")
    parser.add_argument("--with-coords", action="store_true",
                        help="Also extract lat/lon for each node (second pass)")
    parser.add_argument("--landmark-k", type=int, default=12,
                        help="Number of ALT landmarks to build (0 disables; default 12)")
    args = parser.parse_args()

    pbf = Path(args.pbf)
    if not pbf.exists():
        sys.exit(f"Error: file not found — {pbf}")

    build_graph_streaming(pbf, with_coords=args.with_coords, landmark_k=args.landmark_k)
