from fastapi import FastAPI, HTTPException, Response, Cookie, status, Depends, Request
from fastapi.responses import JSONResponse
from firebase_admin import auth, exceptions, credentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ConfigDict
from contextlib import asynccontextmanager
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

import firebase_admin
import datetime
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
#DB_STRING = os.getenv("DB_STRING")

#if not DB_STRING:
#    print("Unable to load Environment Variables. May not start correctly.")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)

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

pooled = ConnectionPool(
    conninfo=os.environ["DB_STRING"],
    min_size=1,
    max_size=2,
    timeout=5,
    check=ConnectionPool.check_connection,
    open=False,
)

class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id_token: str = Field(..., alias="idToken")

@app.post("/auth/sessionLogin")
def session_login(payload: LoginRequest, response: Response):
    id_token = payload.id_token

    try:
        decoded_claims = auth.verify_id_token(id_token, check_revoked=True)
        # Only process if the user signed in within the last 5 minutes.
        if time.time() - decoded_claims.get("auth_time", "300") > 2 * 60:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail = "Sign-In is required")

        expired_in = datetime.timedelta(days=7)
        session_cookie = auth.create_session_cookie(id_token, expires_in=expired_in)

        response.set_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", value=session_cookie, max_age=int(expired_in.total_seconds()), httponly=True, secure=True, samesite="lax")

        cookie_uuid = str(uuid.uuid4())
        print(cookie_uuid)

        return {"status": "200 OK"}

    except auth.InvalidIdTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Token")

    except exceptions.FirebaseError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unable to create session cookie")

@app.post("/auth/sessionLogout")
def session_logout(response: Response, turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session")):
    response.delete_cookie(key="__Secure-turin_session", domain=".turinflow.com.br", httponly=True, secure=True, samesite="lax")

    if turin_session:
        try:
            decoded_claims = auth.verify_session_cookie(turin_session)
            auth.revoke_refresh_tokens(decoded_claims.get("sub", "None"))

        except (auth.InvalidSessionCookieError, exceptions.FirebaseError):
            pass

        return {"status": "200 OK", "message": "Logged out"}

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
            session_cookie,
        )
    except Exception:
        print("Firebase session-cookie verification failed")
        raise HTTPException(
            status_code=401,
            detail="Invalid session",
        ) from None

@app.get("/auth/")
async def homepage():
    return {"status": 200, "message": "You can try your cookies (and its validity) at f.turinflow.com.br/me"}

@app.get("/session/me")
def get_me(turin_session: str | None = Cookie(default=None,alias="__Secure-turin_session"), user: dict = Depends(require_auth)):
    if not turin_session:
        raise HTTPException(status_code=401,detail="Not authenticated")

    try:
        claims = auth.verify_session_cookie(turin_session)
    except (
        auth.InvalidSessionCookieError, auth.ExpiredSessionCookieError, auth.RevokedSessionCookieError,
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session",
        ) from None

    return {
        "message": "Hello, " + claims.get("name", "User") + "!",
        "uid": claims("uid", "None"),
        "email": claims.get("email", "None"),
        "email_verified": claims.get("email_verified", "None"),
        "login_method": claims.get("firebase", {}).get("sign_in_provider", None),
        "name": claims.get("name", "User"),
        "expiry": claims.get("exp", "-1"),
        "picture": claims.get("picture")
    }

@app.get("/health")
def return_health():
    return {"message": "200 OK"}

@app.get("/maps/tile")
def get_tile():
    return {"message": "This endpoint is not yet operational."}

@app.post("/user/create")
def create_user():
    return "Hi"

@app.get("/health/1")
def test_sql():
    with pooled.connection() as conn:
        resulted = conn.execute("SELECT * FROM public.test;").fetchall()

    print(resulted)
    return resulted
