from fastapi import FastAPI, HTTPException, Response, Cookie, status, Depends, Request
from fastapi.responses import JSONResponse
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from firebase_admin import auth, exceptions, credentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ConfigDict
from contextlib import asynccontextmanager
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

import firebase_admin
import datetime
import secrets
import hashlib
import dotenv
import time
import json
import uuid
import os

dotenv.load_dotenv()
service_account_str = os.getenv("SERVICE_CREDENTIALS")

if not service_account_str:
    raise ValueError("SERVICE_CREDENTIALS environment variable is not set")

# 2. Parse the JSON string into a dictionary
service_account_info = json.loads(service_account_str)
cred = credentials.Certificate(service_account_info)
os.environ["GOOGLE_CLOUD_PROJECT"] = "turinflow-app"

if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)

HEX_KEY = os.getenv("ENCRYPTION_KEY")
ENCRYPTION_KEY = bytes.fromhex(HEX_KEY)

VERSION = os.getenv("VERSION")
DB_2 = os.getenv("DB_STRING2")

if VERSION or HEX_KEY or DB_2 is None:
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

@app.get("/auth/")
async def homepage():
    return {"status": 200, "message": "You can try your cookies (and its validity) at by calling [endpoint]/session/me"}

@app.get("/data/routes")
def get_routes(turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session"), user: str = Depends(require_auth)):
    datax = []
    if turin_session:
        with pooled.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT a.* FROM routes AS a JOIN sessions AS b ON a.owner = b.user_id WHERE b.session_id = %s AND b.revocation = false AND b.expiry > now();", (sha256(turin_session),))
                datax = cur.fetchall()

    return datax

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

@app.get("/health")
def return_health():
    return {"message": "200 OK"}

# NOTE: The /api/terms/* endpoints are duplicated in turin_graph/b4.py.
# Keep the two copies in sync.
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
