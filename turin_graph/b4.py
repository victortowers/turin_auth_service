from fastapi import FastAPI, HTTPException, Response, Cookie, status, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contextlib import asynccontextmanager
from psycopg_pool import ConnectionPool
from firebase_admin import auth, exceptions, credentials
from pydantic import BaseModel, Field, ConfigDict
from time import monotonic
from array import array
import firebase_admin
import numpy as np
import datetime
import secrets
import hashlib
import dotenv
import heapq
import math
import json
import time
import os

ROUTING_TIMEOUT_SECONDS = 4.21
EARTH_RADIUS_KM = 6371.0
MAX_EDGE_SPEED_KMH = 120.0  # Must be >= max(edge_speed.npy) for admissibility.
# Weighted A*: >1 trades optimality for speed (bounded suboptimality).
# Set to 1.0 for strict optimality.
HEURISTIC_WEIGHT = 2.0
HEURISTIC_FACTOR = (3600.0 / MAX_EDGE_SPEED_KMH) * HEURISTIC_WEIGHT
# Penalty (seconds) for reversing direction at a node. Turn restrictions alone
# can be bypassed by U-turning at the next node and approaching from the other
# side; this makes the legal ramp/loop cheaper.
UTURN_PENALTY_SECONDS = 30.0

OUT_OF_TIME = object()
NO_ROUTE = object()

dotenv.load_dotenv()
service_account_str = os.getenv("SERVICE_CREDENTIALS")

if not service_account_str:
    raise ValueError("SERVICE_CREDENTIALS environment variable is not set")

# 2. Parse the JSON string into a dictionary
service_account_info = json.loads(service_account_str)
cred = credentials.Certificate(service_account_info)

projectk = os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "turinflow-app")
print(f"Started with {projectk}")

if not firebase_admin._apps:
    firebase_admin.initialize_app(cred, {"projectId": projectk},
    )

HEX_KEY = os.getenv("ENCRYPTION_KEY", "broken")
ENCRYPTION_KEY = bytes.fromhex(HEX_KEY)

VERSION = os.getenv("VERSION")
DB_2 = os.getenv("DB_STRING2")

if VERSION is None:
    print("Environment Variable(s) not found. The app may not start correctly.")

print("Utilizing Version", VERSION, "of key for all encryption operations. All encryption operations will be done utilizing this key.")

pooled = ConnectionPool(
    conninfo=DB_2,
    min_size=1,
    max_size=2,
    timeout=5,
    check=ConnectionPool.check_connection,
    open=True,
)

@asynccontextmanager
async def lifespaned(app: FastAPI):
    pooled.open()
    try:
        yield
    finally:
        pooled.close()


app = FastAPI(redirect_slashes=False, lifespan=lifespaned)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://turinflow.com.br",
    ],
    allow_credentials=True,
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

ALLOWED_ORIGINS = {
    "https://turinflow.com.br",
}

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

@app.middleware("http")
async def csrf_protection(request: Request, call_next):

    if request.method not in SAFE_METHODS:

        origin = request.headers.get("origin")

        if origin not in ALLOWED_ORIGINS:
            return JSONResponse(
                status_code=403,
                content={"detail": "403 Forbidden"}
            )

    return await call_next(request)

def encrypt(value) -> str:
    nonce = secrets.token_bytes(12)
    return bytes.hex(nonce + AESGCM(ENCRYPTION_KEY).encrypt(nonce, value.encode("utf-8"), None))

def decrypt(value) -> str:
    value1 = bytes.fromhex(value)
    nonce = value1[:12]
    ciphertext = value1[12:]

    return AESGCM(ENCRYPTION_KEY).decrypt(nonce, ciphertext, None).decode("utf-8")

def sha256(str1) -> str:
    return hashlib.sha256(str1.encode("utf-8")).hexdigest()

class RoutingRequest(BaseModel):
    node_start: int
    node_end: int

class RouteResponse(BaseModel):
    total_distance_meters: int
    estimated_time_hours: float
    routed: list[list[float]]
    computation_time_ms: int

class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id_token: str = Field(alias="idToken", min_length=1)

def find_position(node_idx):
    position = int(np.searchsorted(node_ids, node_idx))
    if position >= len(node_ids) or node_ids[position] != node_idx:
        raise KeyError(f"Node {node_idx} not found")
    return position

def reverse_position(position_x):
    return int(node_ids[position_x])

def find_node(indice_x, data_x):
      try:
            next_nodes = []
            for x, y in zip(indice_x, data_x):
                  new_x = node_ids[x]
                  next_nodes.append([new_x, y])

            return next_nodes, len(next_nodes)
      except Exception:
            return None

def return_node(array_location):
      data2 = data[indptr[array_location]:indptr[array_location + 1]]
      indices2 = indices[indptr[array_location]:indptr[array_location + 1]]

      return indices2, data2

def node_coordinates(node_psx):
    return coordinates[node_psx]

def haversine_distance(lat1, lon1, target_lat, target_lon):
    distance_lat = target_lat - lat1
    distance_lon = target_lon - lon1

    a = (
        math.sin(distance_lat / 2) ** 2
        + math.cos(lat1)
        * math.cos(target_lat)
        * math.sin(distance_lon / 2) ** 2
    )
    a = min(1.0, max(0.0, a))

    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))

def heuristic_km(lat1, lon1, target_lat, target_lon):
    """Fast equirectangular distance (radians) for the A* heuristic."""
    dlat = target_lat - lat1
    dlon = (target_lon - lon1) * math.cos(lat1)
    return EARTH_RADIUS_KM * math.hypot(dlat, dlon)

def route_distance_km(route):
    total_distance = 0.0
    for (lat1, lon1), (lat2, lon2) in zip(route, route[1:]):
        total_distance += haversine_distance(
            math.radians(lat1),
            math.radians(lon1),
            math.radians(lat2),
            math.radians(lon2),
        )
    return total_distance

def _a_star_search(start_x, end_x, deadline, allow_restricted):
    end_lat = lat_rad[end_x]
    end_lon = lon_rad[end_x]

    # Edge-based A*: the state is a directed edge (u -> v), so turn restrictions
    # (from_way, via_node, to_way) and U-turns can be checked between consecutive
    # edges. Priority: (estimated total time, time travelled, edge, source node).
    # Local aliases keep the hot loop off global lookups.
    indices_l = indices
    data_l = data
    indptr_l = indptr
    lat_l = lat_rad
    lon_l = lon_rad
    forbidden_l = forbidden
    only_l = only
    restricted_l = restricted
    heappush = heapq.heappush
    heappop = heapq.heappop
    heuristic_factor = HEURISTIC_FACTOR
    uturn_penalty = UTURN_PENALTY_SECONDS
    monotonic = time.monotonic

    pq = []
    best_g = {}
    parent = {}
    closed = bytearray(len(data_l))
    nodes_explored = 0

    for edge_idx in range(indptr_l[start_x], indptr_l[start_x + 1]):
        if not allow_restricted and restricted_l and restricted_l[edge_idx]:
            continue
        node_x = indices_l[edge_idx]
        new_time = data_l[edge_idx]
        best_g[edge_idx] = new_time
        parent[edge_idx] = -1
        heuristic = heuristic_km(
            lat_l[node_x], lon_l[node_x], end_lat, end_lon
        ) * heuristic_factor
        heappush(pq, (new_time + heuristic, new_time, edge_idx, start_x))

    while pq:
        if (nodes_explored & 4095) == 0 and monotonic() >= deadline:
            return OUT_OF_TIME, None
        _, time_travelled, edge_idx, source_row = heappop(pq)

        if closed[edge_idx] or time_travelled > best_g[edge_idx]:
            continue

        nodes_explored += 1
        current_row = indices_l[edge_idx]

        if current_row == end_x:
            edges = []
            cursor = edge_idx
            while cursor != -1:
                edges.append(cursor)
                cursor = parent[cursor]
            edges.reverse()
            path = [start_x] + [indices_l[e] for e in edges]
            route = [coordinates[r].tolist() for r in path]
            print(f"✅ Found! {nodes_explored:,} edges explored, "f"{len(route):,} hops")
            return time_travelled, route

        closed[edge_idx] = 1
        forbidden_out = forbidden_l.get(edge_idx)
        only_out = only_l.get(edge_idx)
        start_edge = indptr_l[current_row]
        end_edge = indptr_l[current_row + 1]

        for next_edge in range(start_edge, end_edge):
            if (next_edge & 1023) == 0 and monotonic() >= deadline:
                return OUT_OF_TIME, None

            if not allow_restricted and restricted_l and restricted_l[next_edge]:
                continue
            if only_out is not None and next_edge not in only_out:
                continue
            if forbidden_out is not None and next_edge in forbidden_out:
                continue

            node_x = indices_l[next_edge]
            if closed[next_edge]:
                continue

            # data.npy = ETA in seconds
            new_time = time_travelled + data_l[next_edge]
            if node_x == source_row:
                new_time += uturn_penalty
            prev = best_g.get(next_edge)
            if prev is not None and new_time >= prev:
                continue

            best_g[next_edge] = new_time
            parent[next_edge] = edge_idx
            heuristic = heuristic_km(
                lat_l[node_x], lon_l[node_x], end_lat, end_lon
            ) * heuristic_factor
            heappush(pq, (new_time + heuristic, new_time, next_edge, current_row))

    return NO_ROUTE, None


def a_star(start1, end1, deadline=None, allow_restricted=False):
    try:
        start_x = find_position(start1)
        end_x = find_position(end1)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Invalid Start or End Nodes.") from exc

    if deadline is None:
        deadline = time.monotonic() + ROUTING_TIMEOUT_SECONDS

    end_lat = lat_rad[end_x]
    end_lon = lon_rad[end_x]
    d1 = haversine_distance(
        lat_rad[start_x], lon_rad[start_x], end_lat, end_lon
    )

    print(f"Route: OSM {start1} ({start_x}) to OSM {end1} ({end_x})")
    print(f"Straight distance is {d1:.4f} kilometres")

    if start_x == end_x:
        return 0.0, [coordinates[start_x].tolist()]

    if allow_restricted:
        return _a_star_search(start_x, end_x, deadline, True)

    # Primary pass: avoid fallback-access edges (private/destination). Reserve
    # half the remaining time for a fallback pass in case the destination is
    # only reachable through one of those roads.
    now = time.monotonic()
    remaining = deadline - now
    primary_deadline = now + remaining * 0.5 if remaining > 0 else now
    result = _a_star_search(start_x, end_x, primary_deadline, False)
    if result[0] is not NO_ROUTE and result[0] is not OUT_OF_TIME:
        return result

    return _a_star_search(start_x, end_x, deadline, True)

def _load_array(path, typecode):
    """Load a .npy file into a compact array.array (faster scalar indexing)."""
    out = array(typecode)
    out.frombytes(np.load(path).tobytes())
    return out

coordinates = np.load(".osm_cache/node_coords.npy") #1
lat_rad = array("f")
lat_rad.frombytes(np.deg2rad(coordinates[:, 0]).tobytes())
lon_rad = array("f")
lon_rad.frombytes(np.deg2rad(coordinates[:, 1]).tobytes())
node_ids = np.load(".osm_cache/node_ids.npy")
indices = _load_array(".osm_cache/indices.npy", "i") #2

data = _load_array(".osm_cache/data.npy", "f") #3
shape = np.load(".osm_cache/shape.npy", mmap_mode="r")
indptr = _load_array(".osm_cache/indptr.npy", "i") #4

# Edges marked by osm14.py as fallback-only (access=private/destination).
# Missing file = no fallback edges (old cache).
try:
    _restricted = np.load(".osm_cache/restricted.npy").astype(np.uint8)
    if len(_restricted) == len(data):
        restricted = bytearray(_restricted.tobytes())
    else:
        print(
            f"WARNING: restricted.npy has {len(_restricted)} entries but the graph has "
            f"{len(data)} edges; ignoring fallback-access flags (stale cache?)."
        )
        restricted = bytearray()
except FileNotFoundError:
    restricted = bytearray()
#edge_distance = np.load(".osm_cache/edge_distance.npy", mmap_mode="r")
#edge_speed = np.load(".osm_cache/edge_speed.npy", mmap_mode="r")

# Turn restrictions resolved by osm14.py: forbidden (in_edge -> out_edges) and
# only (in_edge -> allowed out_edges). Missing file = no restrictions (old cache).
forbidden: dict[int, set[int]] = {}
only: dict[int, set[int]] = {}
try:
    with np.load(".osm_cache/restrictions.npz") as _restrictions:
        for a, b in zip(
            _restrictions["forbidden_in"].tolist(),
            _restrictions["forbidden_out"].tolist(),
        ):
            forbidden.setdefault(a, set()).add(b)
        for a, b in zip(
            _restrictions["only_in"].tolist(),
            _restrictions["only_out"].tolist(),
        ):
            only.setdefault(a, set()).add(b)
except FileNotFoundError:
    pass

data_view = np.frombuffer(data, dtype=np.float32)
benchmark_count = 1_000_000
random_indices = np.random.randint(
    0,
    len(data),
    benchmark_count,
    dtype=np.intp,
)

_ = data_view[random_indices].sum()

start = time.perf_counter()
result = data_view[random_indices].sum()
elapsed = time.perf_counter() - start

print(
    f"Random memory access: "
    f"{benchmark_count:,} accesses in {elapsed:.4f}s (expected 0.020s)",
    flush=True,
)
print("nodes:", int(shape[0]), "| directed edges:", len(data), "| avg degree: %.2f" % (len(data) / int(shape[0])))
#start = 1871769061
#start = 31935580 # (Aeroporto de Viracopos)
#start = 1001568698 # (Residência Cidade Jardim)
#start = 2368042870 # (Santa Bárbara Residence)
start = 1871768924 # (Alameda Coimbra)
#end = 4363722848 # (Saída Alpha 0)
end = 245374595 # (Aeroporto de Guarulhos)
#end = 4137343158 # (Fazenda Boa Vista)
#end = 2868730635 # (Vila Galé Angra dos Reis)
#end = 493141051 # (Praia Grande)
#end = 1669971805 # (Taubaté)
# 7891860433 (Mogi das Cruzes)
#end = 12099764350 # (Shopping Village Mall, Rio de Janeiro)
# hi
#1379439636 #(Shopping Morumbi)
#
async def require_auth(
    session_cookie: str | None = Cookie(
        default=None,
        alias="__Secure-turin_session",
    ),
) -> dict:
    if not session_cookie:
        print("Auth failed: session cookie was not received")
        raise HTTPException(
            status_code=401,
            detail="Invalid session",
        ) from None

    try:
        return auth.verify_session_cookie(
            decrypt(session_cookie),
        )
    except Exception:
        print("Firebase session-cookie verification failed")
        raise HTTPException(
            status_code=401,
            detail="Invalid session",
        ) from None

def find_closest_node(lat, lon):
    lat_rad = np.radians(lat)
    lon_rad = np.radians(lon)

    distances = np.sqrt(
        (np.radians(coordinates[:, 0]) - lat_rad) ** 2
        + (np.radians(coordinates[:, 1]) - lon_rad) ** 2
    )

    closest_index = np.argmin(distances)
    closest_node_id = node_ids[closest_index]

    return closest_node_id

@app.post(
    "/routing",
    responses={400: {"description": "Malformed request body"},
    401: {"description": "Authentication is required"},
    403: {"description": "Authentication is invalid"},
    404: {"description": "Invalid Start or End Nodes (not found in Database)."}},
)
def location_search(payload: RoutingRequest, response: Response, user: dict = Depends(require_auth)):
    time1 = monotonic()
    deadline = time1 + ROUTING_TIMEOUT_SECONDS

    try:
        node_start = payload.node_start
        node_end = payload.node_end

        if node_start > 10 ** 12 or node_end > 10 ** 12:
            raise HTTPException(status_code=400,detail="Bad request (Malformed request body)",)

        if node_start < 1 or node_end < 1:
            raise HTTPException(status_code=400,detail="Bad request (Malformed request body)",)

        total_eta, routed = a_star(node_start, node_end, deadline=deadline)

        if total_eta is OUT_OF_TIME:
            time2 = (monotonic() - time1) * 1000

            return {
                "total_distance": None,
                "estimated_time_hours": None,
                "routed": None,
                "time_spent": f"{time2:.3f} ms",
                "detail": f"Out of time. The limit for processing is {ROUTING_TIMEOUT_SECONDS * 1000:.0f}ms.",
            }

        if total_eta is NO_ROUTE:
            time2 = (monotonic() - time1) * 1000

            return {
                "total_distance": None,
                "estimated_time_hours": None,
                "routed": None,
                "time_spent": f"{time2:.3f} ms",
                "detail": "No route found.",
            }

        total_distance = route_distance_km(routed)
        time_spent = monotonic() - time1
        return {
            "total_distance": total_distance,
            "estimated_time_seconds": total_eta,
            "estimated_time_hours": total_eta / 3600,
            "time_spent": time_spent,
            "routed": routed,
        }

    except HTTPException:
        raise

    except Exception as e:
        print(f"Routing error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500,detail=f"Routing failed: {type(e).__name__}: {e}",)

@app.get("/")
async def homepage():
    return {"status": 200, "message": "You can try your cookies (and its validity) at [endpointx]/session/me"}

@app.get("/session/me")
def get_me(turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session"), user: dict = Depends(require_auth)):
    sessioned = False
    claims = {}
    if not turin_session:
        raise HTTPException(status_code=401,detail="Not authenticated")

    try:
        turin_sessioned = decrypt(turin_session)
        claims = auth.verify_session_cookie(turin_sessioned)

        with pooled.connection() as conn:
            rev = conn.execute("SELECT revocation FROM sessions WHERE session_id = %s", (sha256(turin_session),)).fetchone()

        sessioned = bool(rev and rev[0] is False)

    except (
        auth.InvalidSessionCookieError, auth.ExpiredSessionCookieError, auth.RevokedSessionCookieError,
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session",
        ) from None

    except Exception:
        sessioned = "STATUS_UNKNOWN"

    return {
        "message": "Hello, " + (claims.get("name") or "User") + "!",
        "uid": claims.get("uid", "None"),
        "email": claims.get("email", "None"),
        "email_verified": claims.get("email_verified", "None"),
        "login_method": claims.get("firebase", {}).get("sign_in_provider", None),
        "name": claims.get("name") or "User",
        "expiry": claims.get("exp", "-1"),
        "picture": claims.get("picture"),
        "session_valid": sessioned,
    }

@app.post("/auth/sessionLogin")
def session_login(payload: LoginRequest, response: Response):
    id_token = payload.id_token

    try:
        decoded_claims = auth.verify_id_token(id_token, check_revoked=True)
        # Only process if the user signed in within the last 5 minutes.
        if time.time() - decoded_claims.get("auth_time", 300) > 5 * 60:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail = "Sign-In is required")

        expired_in = datetime.timedelta(days=7)
        session_cookie = auth.create_session_cookie(id_token, expires_in=expired_in)
        claimed = auth.verify_session_cookie(session_cookie)
        ad1 = encrypt(session_cookie)
        uidx = claimed.get("uid")
        if not uidx:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Token")

        with pooled.connection() as conn:
            conn.execute(
                "INSERT INTO users (user_id, email_hash) VALUES (%s, %s) ON CONFLICT (user_id) DO NOTHING",
                (uidx, sha256(claimed.get("email") or "[EMAIL]")),
            )
            conn.execute(
                "INSERT INTO sessions (user_id, session_id, expiry, revocation) VALUES (%s, %s, CURRENT_TIMESTAMP + '7 Days', 'False')",
                (uidx, sha256(ad1)),
            )

        response.set_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", value=ad1, max_age=int(expired_in.total_seconds()), httponly=True, secure=True, samesite="lax")
        return {"status": 200}

    except auth.InvalidIdTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Token")

    except exceptions.FirebaseError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unable to create session cookie")

@app.post("/auth/sessionLogout")
def session_logout(response: Response, turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session")):
    response.delete_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", httponly=True, secure=True, samesite="lax")

    if turin_session:
        with pooled.connection() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = %s;", (sha256(turin_session),))

    return {"status": 200, "message": "Logged out successfully."}

@app.get("/health")
def return_health():
    return {"message": "200 OK"}

# NOTE: The /api/terms/* endpoints are duplicated in turin_auth/c3.py.
# Keep the two copies identical.
@app.get("/api/terms/check")
def check_terms(turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session"), user: dict = Depends(require_auth)):
    try:
        with pooled.connection() as conn:
            term1 = conn.execute("SELECT terms FROM users WHERE user_id = %s", (user.get("uid", "None"),)).fetchone()
    except Exception as e:
        print(f"check_terms error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail="Unable to check Terms Service. Try again later.")

    if term1 is None:
        raise HTTPException(status_code=404, detail="User not found")

    if term1[0] is False:
        raise HTTPException(status_code=403, detail="Terms not accepted")

    return {"message": "Terms have been accepted", "status": 200}

@app.post("/api/terms/accept")
def accept_terms(turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session"), user: dict = Depends(require_auth)):
    try:
        with pooled.connection() as conn:
            cur = conn.execute("UPDATE users SET terms = TRUE WHERE user_id = %s", (user.get("uid"),))
            affected = cur.rowcount
    except Exception as e:
        print(f"accept_terms error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail="Unable to update Terms Service. Try again later.") from None

    if affected == 0:
        raise HTTPException(status_code=404, detail="User not found")

    return {"message": "TERMS OK", "status": 200}

try:
    a4 = time.monotonic()
    total_eta, routed = a_star(start, end)
    print(f"{time.monotonic() - a4:.5f} seconds")

except Exception as exc:
    print(f"****** May not start correctly, components may not be loaded properly. {type(exc).__name__}: {exc}")
