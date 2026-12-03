"""Read-only OSM geoencoder API backed by one NumPy raster.

``GEOENCODER_DATASET`` points to a two-dimensional ``uint64`` .npy array.
Each value is an approved OSM node ID; zero means that the cell is unavailable.
The array is loaded with NumPy's read-only memory mapping, so startup does not
copy the raster into process memory.

Coordinates in requests are EPSG:3857 metres: x is easting and y is northing.
Set ``GEOENCODER_MIN_X``, ``GEOENCODER_MAX_Y``, and
``GEOENCODER_CELL_SIZE_M`` to describe the upper-left corner and cell size of
the raster. Row zero starts at max_y and column zero starts at min_x.

This module is the online lookup only. The raster must be compiled and
privacy-validated offline before it is deployed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import numpy as np
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, field_validator


class LookupRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    x: Annotated[StrictInt | StrictFloat, Field(description="Easting in EPSG:3857 metres")]
    y: Annotated[StrictInt | StrictFloat, Field(description="Northing in EPSG:3857 metres")]

    @field_validator("x", "y")
    @classmethod
    def finite_coordinate(cls, value: int | float) -> int | float:
        if isinstance(value, float) and not np.isfinite(value):
            raise ValueError("Coordinates must be finite")
        return value


app = FastAPI(title="TurinFlow Geoencoder", version="1.0.0")

# One immutable mapping shared by requests in this Cloud Run instance. The
# async route performs no awaits during loading or lookup, so initialization is
# atomic within its event loop. Separate Cloud Run instances map it separately.
raster: np.ndarray | None = None


def _get_raster() -> np.ndarray:
    global raster
    if raster is None:
        path = Path(os.environ.get("GEOENCODER_DATASET", "geoencoder.npy"))
        try:
            raster = np.load(path, mmap_mode="r", allow_pickle=False)
        except FileNotFoundError:
            raise HTTPException(status_code=503, detail="Geoencoder dataset is unavailable") from None
        except (OSError, ValueError):
            raise HTTPException(status_code=503, detail="Geoencoder dataset is invalid") from None
        if raster.ndim != 2 or raster.dtype != np.dtype("uint64"):
            raise HTTPException(
                status_code=503,
                detail="Geoencoder dataset must be a two-dimensional uint64 NumPy array",
            )
    return raster


def _grid_setting(name: str) -> float:
    try:
        value = float(os.environ[name])
    except (KeyError, ValueError):
        raise HTTPException(status_code=503, detail=f"Geoencoder setting {name} is missing or invalid") from None
    if not np.isfinite(value):
        raise HTTPException(status_code=503, detail=f"Geoencoder setting {name} is invalid")
    return value


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": 200, "message": "OK"}


@app.post("/geoencode")
async def geoencode(payload: LookupRequest) -> dict[str, int | None]:
    raster = _get_raster()
    min_x = _grid_setting("GEOENCODER_MIN_X")
    max_y = _grid_setting("GEOENCODER_MAX_Y")
    cell_size = _grid_setting("GEOENCODER_CELL_SIZE_M")
    if cell_size <= 0:
        raise HTTPException(status_code=503, detail="Geoencoder cell size must be positive")

    col = int((float(payload.x) - min_x) // cell_size)
    row = int((max_y - float(payload.y)) // cell_size)
    if row < 0 or col < 0 or row >= raster.shape[0] or col >= raster.shape[1]:
        return {"node_id": None}

    node_id = int(raster[row, col])
    return {"node_id": node_id or None}
