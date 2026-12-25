from fastapi import FastAPI, HTTPException, Response, Cookie, status, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contextlib import asynccontextmanager
from psycopg_pool import ConnectionPool
from firebase_admin import auth, exceptions, credentials
from pydantic import BaseModel, Field, ConfigDict
from time import monotonic
import scipy.sparse as sp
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

OUT_OF_TIME = object()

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
    "https://www.turinflow.com.br",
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

class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id_token: str = Field(..., alias="idToken")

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

def a_star(start1, end1, deadline=None):
    try:
        start_x = find_position(start1)
        end_x = find_position(end1)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Invalid Start or End Nodes.") from exc

    if deadline is None:
        deadline = time.monotonic() + ROUTING_TIMEOUT_SECONDS

    end_lat = float(lat_rad[end_x])
    end_lon = float(lon_rad[end_x])
    d1 = haversine_distance(
        float(lat_rad[start_x]), float(lon_rad[start_x]), end_lat, end_lon
    )

    print(f"Route: OSM {start1} ({start_x}) to OSM {end1} ({end_x})")
    print(f"Straight distance is {d1:.4f} kilometres")

    # Priority: (estimated total time, time travelled, internal node)
    pq = [(d1 * HEURISTIC_FACTOR, 0.0, start_x)]
    best_g = {start_x: 0.0}
    parent = {}
    closed = bytearray(len(node_ids))
    nodes_explored = 0

    while pq and time.monotonic() < deadline:
        _, time_travelled, current_row = heapq.heappop(pq)

        if closed[current_row] or time_travelled > best_g.get(current_row, math.inf):
            continue

        nodes_explored += 1

        if current_row == end_x:
            path = []
            cursor = current_row
            while cursor != start_x:
                path.append(cursor)
                cursor = parent[cursor]
            path.append(start_x)
            path.reverse()

            route = [coordinates[r].tolist() for r in path]
            print(f"✅ Found! {nodes_explored:,} nodes explored, "f"{len(route):,} hops")
            return time_travelled, route

        closed[current_row] = 1
        start_edge = int(indptr[current_row])
        end_edge = int(indptr[current_row + 1])

        for edge_idx in range(start_edge, end_edge):
            if (edge_idx & 1023) == 0 and time.monotonic() >= deadline:
                return OUT_OF_TIME, None

            node_x = int(indices[edge_idx])
            if closed[node_x]:
                continue

            # data.npy = ETA in seconds
            new_time = time_travelled + float(data[edge_idx])
            if new_time >= best_g.get(node_x, math.inf):
                continue

            best_g[node_x] = new_time
            parent[node_x] = current_row
            heuristic = haversine_distance(
                float(lat_rad[node_x]), float(lon_rad[node_x]), end_lat, end_lon
            ) * HEURISTIC_FACTOR
            heapq.heappush(pq, (new_time + heuristic, new_time, node_x))

    return OUT_OF_TIME, None

coordinates = np.load(".osm_cache/node_coords.npy") #1
lat_rad = np.deg2rad(coordinates[:, 0])
lon_rad = np.deg2rad(coordinates[:, 1])
node_ids = np.load(".osm_cache/node_ids.npy")
indices = np.load(".osm_cache/indices.npy") #2

data = np.load(".osm_cache/data.npy") #3
shape = np.load(".osm_cache/shape.npy", mmap_mode="r")
indptr = np.load(".osm_cache/indptr.npy") #4
#edge_distance = np.load(".osm_cache/edge_distance.npy", mmap_mode="r")
#edge_speed = np.load(".osm_cache/edge_speed.npy", mmap_mode="r")

A = sp.csr_matrix((data, indices, indptr), shape=tuple(shape))
benchmark_count = 1_000_000
random_indices = np.random.randint(
    0,
    len(data),
    benchmark_count,
    dtype=np.intp,
)

_ = data[random_indices].sum()

start = time.perf_counter()
result = data[random_indices].sum()
elapsed = time.perf_counter() - start

print(
    f"Random memory access: "
    f"{benchmark_count:,} accesses in {elapsed:.4f}s (expected 0.020s)",
    flush=True,
)
print("nodes:", A.shape[0], "| directed edges:", A.nnz,"| avg degree: %.2f" % (A.nnz / A.shape[0]))
A = []
#start = 1871769061
#start = 31935580 # (Aeroporto de Viracopos)
#start = 1001568698 # (Residência Cidade Jardim)
#start = 2368042870 # (Santa Bárbara Residence)
start = 1871768924 # (Alameda Coinbra)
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
    if not turin_session:
        raise HTTPException(status_code=401,detail="Not authenticated")

    try:
        turin_sessioned = decrypt(turin_session)
        claims = auth.verify_session_cookie(turin_sessioned)
    except (
        auth.InvalidSessionCookieError, auth.ExpiredSessionCookieError, auth.RevokedSessionCookieError,
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session",
        ) from None

    return {
        "message": "Hello, " + claims.get("name", "User") + "!",
        "uid": claims["uid"],
        "email": claims.get("email", "None"),
        "email_verified": claims.get("email_verified", "None"),
        "login_method": claims.get("firebase", {}).get("sign_in_provider", None),
        "name": claims.get("name", "User"),
        "expiry": claims.get("exp", "-1"),
        "picture": claims.get("picture")
    }

@app.post("/auth/sessionLogin")
def session_login(payload: LoginRequest, response: Response):
    id_token = payload.id_token

    try:
        decoded_claims = auth.verify_id_token(id_token, check_revoked=True)
        # Only process if the user signed in within the last 5 minutes.
        if time.time() - decoded_claims.get("auth_time", 300) > 2 * 60:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail = "Sign-In is required")

        expired_in = datetime.timedelta(days=7)
        session_cookie = auth.create_session_cookie(id_token, expires_in=expired_in)
        claimed = auth.verify_session_cookie(session_cookie)
        ad1 = encrypt(session_cookie)
        with pooled.connection() as conn:
            conn.execute("INSERT INTO sessions (user_id, session_id, expiry, revocation) VALUES (%s, %s, CURRENT_TIMESTAMP + '7 Days', 'False')", (claimed.get('uid', 'none'), sha256(ad1),))

        response.set_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", value=ad1, max_age=int(expired_in.total_seconds()), httponly=True, secure=True, samesite="lax")
        return {"status": "200 OK"}

    except auth.InvalidIdTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Token")

    except exceptions.FirebaseError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unable to create session cookie")

@app.post("/auth/sessionLogout")
def session_logout(response: Response, turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session")):
    response.delete_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", httponly=True, secure=True, samesite="lax")

    with pooled.connection() as conn:
        conn.execute("DELETE FROM sessions WHERE session_id = %s;", (sha256(turin_session),))

    return {"status": "200", "message": "Logged out successfully."}

@app.get("/health")
def return_health():
    return {"message": "200 OK"}

try:
    a4 = time.monotonic()
    total_eta, routed = a_star(start, end)
    print(f"{time.monotonic() - a4:.5f} seconds")

except Exception as exc:
    print(f"****** May not start correctly, components may not be loaded properly. {type(exc).__name__}: {exc}")
