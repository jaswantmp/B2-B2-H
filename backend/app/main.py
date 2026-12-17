# app/main.py
import os
import sys

# Ensure project root is in sys.path so root-level packages ('ml') are importable when running uvicorn from backend/
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text, inspect

from app.config import settings
from app.database import engine
from app.api.v1.auth import router as auth_router
from app.api.v1.builders import router as builders_router
from app.api.v1.projects import router as projects_router
from app.api.v1.teams import router as teams_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.hackathons import router as hackathons_router
from app.api.v1.ai import router as ai_router
from app.api.v1.team_match import router as team_match_router
from app.api.v1.endpoints.chat import router as chat_router
from app.api.v1.demo import router as demo_router
from app.api.v1.admin import router as admin_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan manager handling app startup and shutdown tasks."""
    print(f"Starting up {settings.app_name} API service...")
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        print("Database connection verified successfully.")

        # Check table existence before seeding
        inspector = inspect(engine)
        if inspector.has_table("skills"):
            from app.database import SessionLocal
            from app.utils.seed_skills import seed_default_skills
            db = SessionLocal()
            try:
                seed_default_skills(db)
            finally:
                db.close()
        else:
            print("Warning: Database table 'skills' does not exist yet. Please run 'alembic upgrade head' to apply database migrations.")

        # Pre-warm ML models during startup
        try:
            from ml.inference import get_inference_engine
            get_inference_engine()
            print("ML inference models loaded successfully.")
        except Exception as ml_err:
            print(f"Warning: ML model pre-warm failed: {ml_err}")

    except Exception as e:
        print(f"Warning: Database connectivity or startup check failed: {e}")
    yield
    # Shutdown
    print(f"Shutting down {settings.app_name} API service...")


app = FastAPI(
    title=f"{settings.app_name} API",
    description="Production-ready FastAPI Backend for student collaboration and hackathon team formation.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# Enable CORS (Cross-Origin Resource Sharing)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Ensure unexpected exceptions return JSON 500 inside CORSMiddleware so CORS headers are preserved."""
    logging.getLogger(__name__).exception(
        "Unhandled server error on %s %s", request.method, request.url.path
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error."},
    )

# Include API v1 routes
app.include_router(auth_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(builders_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(projects_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(teams_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(notifications_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(hackathons_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(ai_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(team_match_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(chat_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(demo_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")
app.include_router(admin_router, prefix=settings.api_v1_str if hasattr(settings, 'api_v1_str') else "/api/v1")




@app.get("/", tags=["system"])
async def root():
    """Welcome route directing clients to API documentation."""
    return {
        "message": f"Welcome to the {settings.app_name} API backend",
        "docs": "/docs",
        "health": "/health"
    }


@app.get("/health", status_code=status.HTTP_200_OK, tags=["system"])
async def health_check():
    """Verify backend system status and database engine connectivity."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {
            "status": "healthy",
            "database": "connected",
            "app": settings.app_name
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database connection error: {str(e)}"
        )
