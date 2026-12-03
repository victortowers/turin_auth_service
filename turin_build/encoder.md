# Building the d4 geoencoder dataset

`osm15.py` creates the `uint64` NumPy raster read by `turin_graph/d4.py`.
Each cell contains an approved OSM node ID; `0` means unavailable. The builder
reuses the graph image's `node_ids.npy` and `node_coords.npy`; it does not make
another routing graph or ship a second copy of those arrays. Temporary PBF
extracts, a disk-backed Osmium location index for building ways, and a small
SQLite property work table are removed when a successful build finishes.

The current compiler is conservative and intentionally under-covers: it uses
closed building ways as OSM property evidence, snaps them to unambiguous nodes
that belong to the same eligible bidirectional OSM way, and only approves an
anchor when the property count, building area, unique represented road length,
and displacement limits pass. One-way roads, shared/intersection nodes,
near-tied access, conflicting raster cells, and cells without sufficient
coverage remain unavailable. OSM building/address data is incomplete and
these counts are heuristics; the output is not a formal anonymity guarantee.

## 1. Download the matching regional source

The project region is clipped from Geofabrik's Sudeste extract. Download the
PBF and its checksum, then validate it with Osmium:

```bash
curl -L --fail --retry 5 \
  -o sudeste-latest.osm.pbf \
  https://download.geofabrik.de/south-america/brazil/sudeste-latest.osm.pbf
curl -L --fail \
  -o sudeste-latest.osm.pbf.md5 \
  https://download.geofabrik.de/south-america/brazil/sudeste-latest.osm.pbf.md5
md5sum -c sudeste-latest.osm.pbf.md5
osmium fileinfo -e sudeste-latest.osm.pbf
```

Geofabrik updates `latest` daily. The graph image records no source-PBF
checksum, so record the image digest and PBF checksum with each release. The
builder matches OSM way refs to existing graph node IDs and skips ways it
cannot match. For a release with exact graph/data versioning, rebuild the graph
arrays and encoder from the same dated PBF.

## 2. Get the existing graph arrays from the router image

Pull the image used by the routing service and copy the two arrays used by the
geoencoder build. The other CSR arrays are not duplicated or needed by this
builder:

```bash
docker pull ghcr.io/victortowers/turin_auth_service:latest
docker create --name turin-cache ghcr.io/victortowers/turin_auth_service:latest
mkdir -p .osm_cache
docker cp turin-cache:/app/.osm_cache/node_ids.npy .osm_cache/node_ids.npy
docker cp turin-cache:/app/.osm_cache/node_coords.npy .osm_cache/node_coords.npy
docker rm turin-cache
```

`node_ids.npy` is sorted and aligned row-for-row with `node_coords.npy`.
Coordinates are latitude/longitude in WGS84; `osm15.py` projects them to
EPSG:3857 in bounded NumPy arrays during compilation.

## 3. Install build tools

The Python packages are listed in `turin_build/pyproject.toml`. The system
also needs Osmium Tool for clipping and filtering the PBF:

```bash
cd turin_build
uv sync
sudo apt-get update
sudo apt-get install -y osmium-tool
```

## 4. Compile the raster

From `turin_build`, run:

```bash
uv run python osm15.py \
  --pbf ../sudeste-latest.osm.pbf \
  --shape shape.geojson \
  --graph-cache ../.osm_cache \
  --output geoencoder.npy
```

The script uses Osmium to clip the PBF to `shape.geojson`, filters roads and
building ways into temporary inputs, and streams those into the build. The
existing graph arrays are loaded read-only. Buildings are staged in SQLite;
the node-location index used to resolve building-way geometry is file-backed.
The output raster is written with `numpy.open_memmap` at 50 m cell spacing, so
the full raster is never allocated as a Python array. A successful build
prints the raster shape and size, approved/candidate anchor counts, elapsed
time, and measured peak process RSS. It also writes `geoencoder.npy.json` with
the grid metadata and policy thresholds.

## 5. Configure d4

Set these variables to the values printed in `geoencoder.npy.json`:

```bash
export GEOENCODER_DATASET=/path/to/geoencoder.npy
export GEOENCODER_MIN_X=<min_x>
export GEOENCODER_MAX_Y=<max_y>
export GEOENCODER_CELL_SIZE_M=50
```

Deploy the `.npy` raster read-only with `d4.py`. The runtime maps only this
single raster. Input points are EPSG:3857 easting/northing in metres; points in
unavailable cells return `{"node_id": null}`.

## 6. Check the generated dataset

The build fails on missing/malformed graph arrays, no matching eligible roads,
or invalid PBF processing. Review the printed RSS and the sidecar report. A
dataset with zero approved anchors is a valid fail-closed output, but it is not
useful coverage and must not be deployed as a completed regional build.

For a constrained-memory run, put the build inside a container with a 900 MiB
memory limit and enough disk for the downloaded PBF, temporary Osmium index,
SQLite staging, and approximately 425 MiB raster file:

```bash
docker run --rm --memory=900m \
  -v "$PWD:/work" -w /work/turin_build \
  <builder-image> \
  uv run python osm15.py \
    --pbf /work/sudeste-latest.osm.pbf \
    --shape shape.geojson \
    --graph-cache /work/.osm_cache \
    --output geoencoder.npy
```

The measured process RSS from the actual build is the acceptance evidence for
the 1 GiB target; memory mapping alone is not treated as that evidence.
