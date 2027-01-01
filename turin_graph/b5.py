from fastapi import FastAPI, HTTPException, Response, Cookie, status, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contextlib import asynccontextmanager, contextmanager
from psycopg_pool import ConnectionPool
from firebase_admin import auth, exceptions, credentials
from pydantic import BaseModel, Field, ConfigDict
from time import monotonic
import firebase_admin, numpy as np, datetime, logging, secrets, hashlib, dotenv, heapq, math, json, traceback, time, sys, os


MODULE_START = time.perf_counter()
dotenv.load_dotenv()
logger = logging.getLogger("turin")

class JsonFormatter(logging.Formatter):
    def __init__(self, service, version, environment):
        super().__init__()
        self.service, self.version, self.environment = service, version, environment
    def format(self, record):
        p = {
            "timestamp": datetime.datetime.fromtimestamp(record.created, tz=datetime.timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "service_version": self.version,
            "environment": self.environment,
            "logger": record.name,
            "event": record.getMessage(),
        }
        f = getattr(record, "fields", None)
        if isinstance(f, dict):
            p.update(f)
        if record.exc_info:
            p["exception"] = {
                "type": record.exc_info[0].__name__ if record.exc_info[0] else None,
                "message": str(record.exc_info[1]),
            }
        return json.dumps(p, ensure_ascii=False, default=str)

logger.setLevel(getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))
logger.propagate = False
for _h in list(logger.handlers):
    logger.removeHandler(_h)
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(JsonFormatter(
    os.getenv("OTEL_SERVICE_NAME", "turin-graph"),
    os.getenv("SERVICE_VERSION") or os.getenv("K_REVISION") or os.getenv("GIT_SHA") or "unknown",
    os.getenv("DEPLOYMENT_ENVIRONMENT") or os.getenv("ENVIRONMENT") or "production",
))
logger.addHandler(_handler)

def log(level, event, **fields):
    getattr(logger, level)(event, extra={"fields": fields} if fields else None)

service_account_str = os.getenv("SERVICE_CREDENTIALS")
def sha256(str1): return hashlib.sha256(str1.encode("utf-8")).hexdigest()

if not service_account_str:
    #log("warning", "startup.service_account", variable="service_account_str")
    raise ValueError("SERVICE_CREDENTIALS environment variable is not set")

service_account_info = json.loads(service_account_str)
cred = credentials.Certificate(service_account_info)
projectk = os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "turinflow-app");
print(f"Starting Authentication Module with project ID {sha256(projectk)[:8]}")

if not firebase_admin._apps:
    firebase_admin.initialize_app(cred, {"projectId": projectk})

HEX_KEY = os.getenv("ENCRYPTION_KEY", "broken");
ENCRYPTION_KEY = bytes.fromhex(HEX_KEY);
VERSION, DB_2 = os.getenv("VERSION"), os.getenv("DB_STRING2")

if VERSION is None:
    print("Encryption Key Version is missing. It will NOT run correctly.")
else:
    print(f"Starting to utilize Version {VERSION} for Encryption Keys. ID: {sha256(HEX_KEY)[:8]}")
pooled = ConnectionPool(conninfo=DB_2, min_size=1, max_size=2, timeout=5, check=ConnectionPool.check_connection, open=True)

@asynccontextmanager
async def lifespaned(app: FastAPI):
    pooled.open()
    try:
        yield
    finally:
        pooled.close()

app = FastAPI(redirect_slashes=False, lifespan=lifespaned);

app.add_middleware(CORSMiddleware,
    allow_origins=["https://turinflow.com.br"],
    allow_credentials=True, allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type"]
)

ALLOWED_ORIGINS = {"https://turinflow.com.br", "https://www.turinflow.com.br"};
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

@app.middleware("http")
async def csrf_protection(request: Request, call_next):
    if request.method not in SAFE_METHODS and request.headers.get("origin") not in ALLOWED_ORIGINS: return JSONResponse(status_code=403, content={"detail": "403 Forbidden"})
    return await call_next(request)

@app.middleware("http")
async def request_logging(request: Request, call_next):
    started, status_code = time.perf_counter(), 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        if request.url.path != "/health":
            route = request.scope.get("route");
            path = getattr(route, "path", request.url.path);
#            log("info", "http.request", method=request.method, path=path, status=status_code, duration_ms=round((time.perf_counter() - started) * 1000, 2))

class RoutingRequest(BaseModel): node_start: int; node_end: int
class RouteResponse(BaseModel): total_distance_meters: int; estimated_time_hours: float; routed: dict; computation_time_ms: int
class LoginRequest(BaseModel): model_config = ConfigDict(populate_by_name=True); id_token: str = Field(alias="idToken", min_length=1)

def encrypt(value):
    nonce = secrets.token_bytes(12);
    return bytes.hex(nonce + AESGCM(ENCRYPTION_KEY).encrypt(nonce, value.encode("utf-8"), None))

def decrypt(value):
    value1 = bytes.fromhex(value);
    return AESGCM(ENCRYPTION_KEY).decrypt(value1[:12], value1[12:], None).decode("utf-8")

def find_position(node_idx):
    position = int(np.searchsorted(node_ids, node_idx))
    assert position < len(node_ids) and node_ids[position] == node_idx
    return position

def reverse_position(position_x): return int(node_ids[position_x])

def find_node(indice_x, data_x):
    try:
        r = [[node_ids[x], y] for x, y in zip(indice_x, data_x)]; return r, len(r)
    except Exception:
        return None

def return_node(array_location):
    s = slice(indptr_mv[array_location], indptr_mv[array_location + 1]);
    return indices_mv[s], data_mv[s]

def node_coordinates(node_psx): return coordinates[node_psx]
def radians(dict1): return np.radians(dict1)

def heuristic(node_idx, lat2, lon2):
    return (straight_distance(node_idx, lat2, lon2) / 95) * 3600

def heuristic_1(node_idx, lat2, lon2):
    return (straight_distance(node_idx, lat2, lon2) / 25) * 3600

def straight_distance(node_idx, lat2, lon2):
    lat1, lon1 = math.radians(coords_mv[node_idx, 0]), math.radians(coords_mv[node_idx, 1])
    dlat, dlon = lat2 - lat1, lon2 - lon1;
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2;
    return 2 * 6371 * math.asin(math.sqrt(a))

def a_star(start1, end1):
    started = time.perf_counter()

    try:
        try:
            start_x, end_x = find_position(start1), find_position(end1)
        except Exception:
            raise HTTPException(status_code=404, detail="Invalid Start or End Nodes.")

        end_lat, end_lon = math.radians(coords_mv[end_x, 0]), math.radians(coords_mv[end_x, 1])

        d1 = straight_distance(start_x, end_lat, end_lon)
        print(f"Routing between {start_x} and {end_x}, distance about {d1:.3f}km.")
        pq, visited, parent, nodes_explored, deadlined = [], set(), {}, 0, time.monotonic() + 4.21

        lm_pairs = None
        #if LANDMARKS:
        #    pairs = [(d, d[end_x]) for d in LANDMARKS if d[end_x] != ALT_INF]
        #    if pairs:
        #        lm_pairs = pairs
        #        h_cache = {}
        #        h_start = 0
       # #        for d, lt in lm_pairs:
        #            diff = (lt - d[start_x]) * ALT_SCALE - ALT_SCALE
        #            h_start = max(h_start, diff)
        #        heapq.heappush(pq, (h_start * ALT_WEIGHT, 0.0, start_x, -1))

        if lm_pairs is None:
            h_cache = None
            heapq.heappush(pq, (d1, 0.0, start_x, -1))

        while pq and time.monotonic() < deadlined:
            estimated, time_travelled, current_row, source_row = heapq.heappop(pq)
            nodes_explored += 1

            if current_row in visited:
                continue

            visited.add(current_row)
            parent[current_row] = source_row
            if current_row == end_x:
                row_path = []
                cursor = end_x
                while cursor != -1:
                    row_path.append(cursor)
                    cursor = parent[cursor]
                row_path.reverse()
                pathx = [(float(coordinates[r][0]), float(coordinates[r][1])) for r in row_path]
                elapsed = time.perf_counter() - started
                hops = len(row_path)
                print(f"{hops} Hops, {elapsed*1000:.4f}ms.")
                return time_travelled, pathx

            next_candidates, next_weights = return_node(current_row)
            for i in range(len(next_candidates)):
                node_x = next_candidates[i]
                if node_x in visited:
                    continue

                new_time = time_travelled + next_weights[i]
                #if lm_pairs is not None:
                #    h = h_cache.get(node_x, -1)
                #    if h < 0:
                #        h = 0
                #        for d, lt in lm_pairs:
                ##            diff = (lt - d[node_x]) * ALT_SCALE - ALT_SCALE
                #            h = max(h, diff)
                #        if len(h_cache) >= 50000:
                #            h_cache.clear()
                #        h_cache[node_x] = h
                #    est = new_time + h * ALT_WEIGHT
                #else:
                est = new_time + heuristic_1(node_x, end_lat, end_lon)
                heapq.heappush(pq, (est, new_time, node_x, current_row))
        elapsed = time.perf_counter() - started
        print("Unable to calculate a valid route.")
        return "out_of_time", "out_of_time"

    except HTTPException:
        raise
    except Exception as exc:
        print(exc); raise

graph_time = time.perf_counter()
coordinates = np.load(".osm_cache/node_coords.npy")
node_ids = np.load(".osm_cache/node_ids.npy")
indices = np.load(".osm_cache/indices.npy")
data = np.load(".osm_cache/data.npy")
shape, indptr = np.load(".osm_cache/shape.npy", mmap_mode="r"), np.load(".osm_cache/indptr.npy")
indices_mv, data_mv, indptr_mv, coords_mv = memoryview(indices), memoryview(data), memoryview(indptr), memoryview(coordinates)
time_elapsed = time.perf_counter() - graph_time
print("Coordinates, Nodes, Indices, Shapes loaded.")

try:
    restricted = np.load(".osm_cache/restricted.npy").astype(np.uint8)
    if len(restricted) == len(data):
        restricted = bytearray(restricted.tobytes())
    else:
        print(
            f"WARNING: restricted.npy has {len(restricted)} entries but the graph has "
            f"{len(data)} edges; ignoring fallback-access flags (stale cache?)."
        )
        restricted = bytearray()

except FileNotFoundError:
    restricted = bytearray()

# Turn Restrictions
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

start, end = 1871768924, 37354829
ALT_WEIGHT, ALT_SCALE, ALT_INF = 3, 2, 65535
# LANDMARK_MODE: "auto" = use landmarks when available, else straight-line heuristic;
#                "on"   = require landmarks (startup fails if missing);
#                "off"  = never load landmarks (always straight-line heuristic).
LANDMARK_MODE = os.getenv("LANDMARK_MODE", "auto").strip().lower()
if LANDMARK_MODE not in ("auto", "on", "off"):
    print(f"WARNING: unknown LANDMARK_MODE={LANDMARK_MODE!r}; using 'auto'.")
    LANDMARK_MODE = "auto"

LANDMARK_PATH = os.getenv("LANDMARK_PATH", "")
if LANDMARK_MODE != "off" and not os.path.exists(LANDMARK_PATH):
    _here = os.path.dirname(os.path.abspath(__file__))
    for _fallback_lm in (
        os.path.join(".osm_cache", "landmark_dist_u16_k12.npy"),
        os.path.join(_here, ".osm_cache", "landmark_dist_u16_k12.npy"),
        os.path.join(_here, "proto_cache", "landmark_dist_u16_k12.npy"),
    ):
        if os.path.exists(_fallback_lm):
            LANDMARK_PATH = _fallback_lm
            break

if LANDMARK_MODE == "off":
    LANDMARKS = []
elif not os.path.exists(LANDMARK_PATH):
    if LANDMARK_MODE == "on":
        raise FileNotFoundError(f"LANDMARK_MODE=on but landmark table not found (LANDMARK_PATH={LANDMARK_PATH!r})")
    LANDMARKS = []
else:
    try:
        # Standard .npy, loaded by numpy; memoryview rows are zero-copy views that index as plain Python ints
        # (keeps the hot-loop lookups fast and avoids uint16 underflow in the heuristic).
        LANDMARKS = [memoryview(row) for row in np.load(LANDMARK_PATH)]
    except Exception as exc:
        if LANDMARK_MODE == "on":
            raise
        LANDMARKS = []

async def require_auth(session_cookie: str | None = Cookie(default=None, alias="__Secure-turin_session")) -> dict:
    if not session_cookie:
        raise HTTPException(status_code=401, detail="Invalid session") from None
    try:
        claims = auth.verify_session_cookie(decrypt(session_cookie))
        return claims
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid session") from None

def find_closest_node(lat, lon):
    lat_rad, lon_rad = np.radians(lat), np.radians(lon);
    distances = np.sqrt((np.radians(coordinates[:, 0]) - lat_rad) ** 2 + (np.radians(coordinates[:, 1]) - lon_rad) ** 2);
    return node_ids[np.argmin(distances)]

@app.post("/routing",
    responses={
        400: {"description": "Malformed request body"},
        401: {"description": "Authentication is required"},
        403: {"description": "Authentication is invalid"},
        404: {"description": "Invalid Start or End Nodes (not found in Database)."
        }
    }
)

def location_search(payload: RoutingRequest, user: dict = Depends(require_auth)):
    request_started = monotonic()

    try:
        node_start, node_end = payload.node_start, payload.node_end
        if node_start > 10 ** 12 or node_end > 10 ** 12 or node_start < 1 or node_end < 1:
            raise HTTPException(status_code=400, detail="Bad request (Malformed request body)")

        time1 = monotonic()
        total_eta, routed = a_star(node_start, node_end)

        if total_eta == "TIMEOUT":
            return {"total_distance": None, "estimated_time_hours": None, "routed": None, "time_spent": f"{(monotonic() - time1) * 1000:.3f} ms", "detail": "Out of time. The limit for processing is 4210ms."}
        else:
            return {"total_distance": 0, "estimated_time_seconds": total_eta, "estimated_time_hours": total_eta / 3600, "time_spent": f"{monotonic() - time1:.3f}", "routed": routed}
    except HTTPException:
       raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Routing failed: {type(exc).__name__}: {exc}")
    finally:
        elapsed = monotonic() - request_started
        print("Request Elapse Time: ", elapsed, " seconds")

@app.get("/")
async def homepage():
    return {"status": 200, "message": "You can try your cookies (and its validity) at [endpointx]/session/me"}

@app.get("/session/me")
def get_me(turin_session: str | None = Cookie(default=None, alias="__Secure-turin_session")):
    if not turin_session:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        claims = auth.verify_session_cookie(decrypt(turin_session))

        with pooled.connection() as conn:
            rev = conn.execute("SELECT revocation FROM sessions WHERE session_id = %s",(sha256(turin_session)))

        sessioned = bool(rev and rev[0] is False)
    except (auth.InvalidSessionCookieError, auth.ExpiredSessionCookieError, auth.RevokedSessionCookieError) as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired session") from None

    return {"session_valid": sessioned, "message": "Hello, " + claims.get("name", "User") + "!", "uid": claims["uid"], "email": claims.get("email", "None"), "email_verified": claims.get("email_verified", "None"), "login_method": claims.get("firebase", {}).get("sign_in_provider", None), "name": claims.get("name", "User"), "expiry": claims.get("exp", "-1"), "picture": claims.get("picture")}

@app.post("/auth/sessionLogin")
def session_login(payload: LoginRequest, response: Response):
    id_token = payload.id_token
    try:
        decoded_claims = auth.verify_id_token(id_token, check_revoked=True)

        if time.time() - decoded_claims.get("auth_time") > 5 * 60:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign-In is required")

        session_cookie = auth.create_session_cookie(id_token, expires_in=datetime.timedelta(days=7))
        claimed = auth.verify_session_cookie(session_cookie)
        ad1 = encrypt(session_cookie)
        with pooled.connection() as conn:
            conn.execute("INSERT INTO sessions (user_id, session_id, expiry, revocation) VALUES (%s, %s, CURRENT_TIMESTAMP + '7 Days', 'False')", (claimed.get("uid", "none"), sha256(ad1)))
            rowd = conn.execute("SELECT * FROM sessions WHERE session_id = %s", (sha256(ad1))).fetchone()

        if rowd:
            response.set_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", value=ad1, max_age=int(expired_in.total_seconds()), httponly=True, secure=True, samesite="lax")
            return {"status": "200 OK"}

        else:
            raise HTTPException(status_code=500, detail="Unable to create session")

    except auth.InvalidIdTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Token")
    except exceptions.FirebaseError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unable to create session cookie")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Unable to create session")

@app.post("/auth/sessionLogout")
def session_logout(response: Response, turin_session: str | None = Cookie(default=None, alias="__Secure-turin_session")):
    response.delete_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", httponly=True, secure=True, samesite="lax")
    with pooled.connection() as conn:
        cur1 = conn.execute("DELETE FROM sessions WHERE session_id = %s;", (sha256(turin_session),))
        counted = cur1.rowcount()

        if counted == 1:
            return {"status": "200", "message": "Logged out successfully."}
        else:
            raise HTTPException(status_code=400, details="Unable to log out.")


@app.get("/api/terms/check")
def check_terms(user: dict = Depends(require_auth)):
    try:
        with pooled.connection() as conn:
            term1 = conn.execute("SELECT terms FROM users WHERE user_id = %s", (user.get("uid", "None"),)).fetchone()
    except Exception as e:
        print(f"Unable to check Terms: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail="Unable to check Terms Service. Try again later.")

    if term1 is None:
        raise HTTPException(status_code=404, detail="User not found")

    if term1[0] is True:
        return {"message": "Terms have been accepted", "status": 200}
    else:
        raise HTTPException(status_code=403, detail="Terms not accepted")

@app.post("/api/terms/accept")
def accept_terms(user: dict = Depends(require_auth)):
    try:
        with pooled.connection() as conn:
            cur = conn.execute("UPDATE users SET terms = TRUE WHERE user_id = %s", (user.get("uid"),))
            affected = cur.rowcount
    except Exception as e:
        print(f"Error in accepting Terms: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail="Unable to update Terms Service. Try again later.") from None

    if affected == 0:
        raise HTTPException(status_code=404, detail="User not found")
    if affected > 1:
        raise HTTPException(status_code=503, detail="Multiple database entries were changed. Review any changes and make sure users are non-duplicated.")
    return {"message": "TERMS OK", "status": 200}

@app.get("/health")
def return_health():
    return {"message": "200 OK"}

smoke1 = time.perf_counter()
try:
    start, end = 1871768924, 1001568698
    total_distance, routed = a_star(start, end)
except Exception:
    elapsed = time.perf_counter() - smoke1
    print(f"Excessive time has elapsed: {elapsed*1000:.3f}")
finally:
    elapsed = time.perf_counter() - smoke1
    print(f"Finalized in {elapsed*1000:.3f}ms")
