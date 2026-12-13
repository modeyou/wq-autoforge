"""Offline local dashboard; remote BRAIN reads require an explicit refresh."""

from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import Field, FiniteFloat, ValidationError

from ..brain.client import BrainError, CaptchaRequiredError
from ..config import Config, RefillBackend
from ..ops import candidate_pool
from ..ops.season_inventory import refresh_baseline
from ..ops.control import (CandidateStatusChange, ControlService, PlanPatch, SeedInput, SeedStatusChange, StatusChange)

_HOST = "127.0.0.1"


class PoolQuery(Config):
    view: str = Field("all", json_schema_extra={"enum": list(candidate_pool.VIEWS)})
    text: str = Field("", max_length=500)
    filters: dict[str, str] = {}
    ranges: dict[str, tuple[FiniteFloat | None, FiniteFloat | None]] = {}
    start: date | None = None
    end: date | None = None
    page: int = Field(1, ge=1)
    sort: str = "created_at"
    desc: bool = True


class Basket(Config):
    ids: list[str] = Field(min_length=1, max_length=100)


class GeniusRefresh(Config):
    season: str = ""


class RefillRequest(Config):
    backend: RefillBackend | None = None
    force: bool = True


def serve(root_dir=Path("."), *, host=_HOST, port=8899):
    if host != _HOST:
        raise ValueError("Web Command Center must bind to 127.0.0.1")
    import uvicorn
    uvicorn.run(create_app(root_dir), host=host, port=port)


def create_app(root_dir=Path("."), *, service=None):
    app = FastAPI(title="Autoforge Command Center")
    svc = service or ControlService(root_dir)
    db = svc.store
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[_HOST, "testserver"])

    @app.middleware("http")
    async def protect_local_controls(request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            host = request.headers.get("host")
            if (origin and urlsplit(origin).netloc != host
                    or request.headers.get("sec-fetch-site") == "cross-site"
                    or request.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
                return JSONResponse({"detail": "Local controls require a same-origin JSON request"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        return response

    @app.exception_handler(RequestValidationError)
    async def request_invalid(_, exc):
        return JSONResponse({"detail": "Invalid fields: " + ", ".join(
            ".".join(map(str, e["loc"])) for e in exc.errors())}, status_code=422)

    @app.exception_handler(ValueError)
    async def invalid(_, exc):
        detail = ("Invalid configuration: " + ", ".join(".".join(map(str, e["loc"])) or "plan" for e in exc.errors())
                  if isinstance(exc, ValidationError) else str(exc))
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(KeyError)
    async def missing(_, exc):
        return JSONResponse({"detail": "Record not found"}, status_code=404)

    @app.exception_handler(BrainError)
    async def brain_error(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409 if isinstance(exc, CaptchaRequiredError) else 502)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(Path(__file__).parent / "static/index.html", media_type="text/html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/api/overview")
    def overview():
        return svc.overview()

    @app.post("/api/control/status")
    def worker_status(change: StatusChange):
        return svc.control_worker(change)

    @app.post("/api/control/plan")
    def plan(change: PlanPatch):
        return svc.update_plan(change, source="web")

    @app.post("/api/control/refill")
    def refill(req: RefillRequest):
        return svc.trigger_refill(backend=req.backend, force=req.force)

    @app.post("/api/control/shelve-waiting")
    def shelve_waiting():
        return svc.shelve_waiting_batches()

    @app.post("/api/control/retry-shelved")
    def retry_shelved():
        return svc.retry_shelved_batches()

    @app.get("/api/seeds")
    def seeds(status: str | None = None, track: str | None = None, limit: int = Query(100, ge=1, le=500)):
        return db.list_idea_seeds(status, track, limit)

    @app.post("/api/seeds", status_code=201)
    def add_seed(seed: SeedInput):
        return svc.add_seed(seed, source="web")

    @app.post("/api/seeds/{seed_id}/status")
    def seed_status(seed_id: str, change: SeedStatusChange):
        db.update_seed_status(seed_id, change.status, change.notes)
        return db.get_idea_seed(seed_id)

    @app.get("/api/candidates")
    def candidates(track: str | None = None, status: str | None = None, limit: int = Query(200, ge=1, le=500)):
        return db.list_candidates(track, status, limit)

    @app.get("/pool.js", include_in_schema=False)
    def pool_script():
        return FileResponse(Path(__file__).parent / "static/pool.js", media_type="text/javascript")

    @app.post("/api/pool/search")
    def search_pool(query: PoolQuery):
        return candidate_pool.search(svc, query)

    @app.get("/api/pool/detail/{alpha_id}")
    def pool_detail(alpha_id: str, history: bool = False):
        return candidate_pool.detail(svc, alpha_id, history)

    @app.post("/api/pool/basket")
    def project_basket(request: Basket):
        return candidate_pool.basket(svc, request.ids)

    @app.post("/api/pool/refresh")
    def sync_inventory():
        return refresh_baseline(svc)

    @app.post("/api/candidates/{alpha_id}/status")
    def candidate_status(alpha_id: str, change: CandidateStatusChange):
        return svc.mark_candidate(alpha_id, change.status)

    @app.post("/api/candidates/{alpha_id}/polish", status_code=201)
    def candidate_polish(alpha_id: str):
        return svc.polish_alpha(alpha_id)

    @app.get("/api/runs")
    def runs(track: str | None = None, status: str | None = None, limit: int = Query(50, ge=1, le=500)):
        return db.list_runs(track, status, limit)

    @app.get("/api/events")
    def events(event_type: str | None = None, level: str | None = None, limit: int = Query(100, ge=1, le=500)):
        return db.list_events(limit, event_type, level)

    @app.get("/api/pyramids")
    def pyramids(request: Request, season: str = ""):
        site = request.headers.get("sec-fetch-site")
        origin = request.headers.get("origin")
        if site in {"cross-site", "same-site"} or (origin and urlsplit(origin).netloc != request.headers.get("host")):
            return JSONResponse({"detail": "Pyramid targets require a same-origin request"}, status_code=403)
        return svc.pyramid_targets(season)

    @app.get("/api/account-ops")
    def account_ops(request: Request):
        site = request.headers.get("sec-fetch-site")
        origin = request.headers.get("origin")
        if site in {"cross-site", "same-site"} or (origin and urlsplit(origin).netloc != request.headers.get("host")):
            return JSONResponse({"detail": "Account ops require a same-origin request"}, status_code=403)
        return svc.account_ops()

    @app.get("/api/genius")
    def genius(what_if: str = Query("", max_length=600), season: str = ""):
        return svc.genius_rank(what_if=what_if, season=season)

    @app.post("/api/genius/refresh")
    def genius_refresh(params: GeniusRefresh | None = None):
        return svc.genius_rank(season=params.season if params else "", refresh=True)

    @app.get("/api/reports")
    def reports(limit: int = Query(30, ge=1, le=100)):
        return db.list_daily_reports(limit)

    @app.get("/api/reports/{report_date}")
    def report(report_date: str):
        return svc.report(report_date)

    return app
