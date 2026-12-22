"""FastAPI app: read-only entry/pattern routes plus settings/connect mutations."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from lib.error_reporting import init_error_reporting

from routes import connect, entries, patterns, search
from routes import settings as settings_route
from security_headers import API_CSP, SecurityHeadersMiddleware
from settings import settings

init_error_reporting(settings.sentry_dsn)

app = FastAPI(title="Kindred Web Backend")

_origins_raw = os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:5173")
_origins = [o.strip() for o in _origins_raw.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_static = (Path(__file__).parent / "static").resolve()
# Added after CORS so it wraps it: preflights are answered there. A build without
# csp.txt fails at startup rather than serving the app with no policy.
app.add_middleware(
    SecurityHeadersMiddleware,
    csp=(_static / "csp.txt").read_text() if _static.exists() else API_CSP,
    docs_paths=frozenset(p for p in (app.docs_url, app.redoc_url) if p),
)

for r in (
    entries.router,
    patterns.router,
    search.router,
    settings_route.router,
    connect.router,
):
    app.include_router(r)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


# Serve the built React frontend. Static assets are served directly; all
# other GET requests fall back to index.html (SPA client-side routing).
if _static.exists():
    app.mount("/assets", StaticFiles(directory=_static / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str) -> FileResponse:
        # Resolve and require containment: `..` segments and absolute paths
        # (e.g. `//etc/passwd`) must never escape the static root (SEC-002).
        candidate = (_static / full_path).resolve()
        if candidate.is_relative_to(_static) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_static / "index.html")
