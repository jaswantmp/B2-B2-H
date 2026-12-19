"""
Regression tests for P0 security fixes and P1 runtime defect fixes.
Uses isolated mocks/in-memory objects so it never touches production PostgreSQL or external APIs.
"""

import os
import sys
import time
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, AsyncMock, patch

backend_path = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_path not in sys.path:
    sys.path.insert(0, backend_path)

from fastapi import HTTPException
from starlette.websockets import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.config import Settings, INSECURE_DEFAULT_SECRET_KEY
from app.main import app
from app.dependencies import get_current_user
from app.database import get_db
from app.utils.security import create_access_token
from app.schemas.ai import ProjectIdeaRequest, ProjectIdeaResponse


class TestJWTConfigValidation(unittest.TestCase):
    def test_production_rejects_default_secret_key(self):
        with self.assertRaises(ValueError) as ctx:
            Settings(
                _env_file=None,
                app_env="production",
                secret_key=INSECURE_DEFAULT_SECRET_KEY,
                smtp_host="smtp.example.com",
                smtp_port=587,
                emails_from_email="noreply@b2b2h.com",
            )
        self.assertIn("SECRET_KEY", str(ctx.exception))

    def test_production_rejects_short_secret_key(self):
        with self.assertRaises(ValueError):
            Settings(
                _env_file=None,
                app_env="production",
                secret_key="short-secret",
                smtp_host="smtp.example.com",
                smtp_port=587,
                emails_from_email="noreply@b2b2h.com",
            )

    def test_production_accepts_jwt_secret_key_alias(self):
        strong_key = "a" * 40
        env_override = {k: v for k, v in os.environ.items() if k.upper() != "SECRET_KEY"}
        env_override["JWT_SECRET_KEY"] = strong_key
        with patch.dict(os.environ, env_override, clear=True):
            cfg = Settings(
                _env_file=None,
                app_env="production",
                smtp_host="smtp.example.com",
                smtp_port=587,
                emails_from_email="noreply@b2b2h.com",
            )
        self.assertEqual(cfg.secret_key, strong_key)


class TestWebSocketChatAuthorization(unittest.TestCase):
    def _make_db_session(self, user_obj, membership_obj):
        db = MagicMock()

        def query_side_effect(model):
            q = MagicMock()
            model_name = getattr(model, "__name__", "")
            if model_name == "User":
                q.filter.return_value.first.return_value = user_obj
            elif model_name == "TeamMember":
                q.filter.return_value.first.return_value = membership_obj
            elif model_name == "ChatMessage":
                q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
            return q

        db.query.side_effect = query_side_effect
        return db

    def test_unauthorized_non_member_rejected(self):
        from app.api.v1.endpoints import chat as chat_module

        user = SimpleNamespace(id="user-1", name="Intruder", avatar=None, is_active=True)
        token = create_access_token({"sub": "user-1"})
        fake_db = self._make_db_session(user_obj=user, membership_obj=None)

        with patch.object(chat_module, "SessionLocal", return_value=fake_db), \
             patch.object(chat_module.manager, "connect", new=AsyncMock()) as mock_connect:
            client = TestClient(app)
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(f"/api/v1/ws/team-999?token={token}"):
                    pass
            self.assertEqual(ctx.exception.code, 1008)
            mock_connect.assert_not_called()

    def test_authorized_team_member_allowed(self):
        from app.api.v1.endpoints import chat as chat_module

        user = SimpleNamespace(id="user-2", name="Member", avatar=None, is_active=True)
        membership = SimpleNamespace(id="tm-1", team_id="team-1", user_id="user-2")
        token = create_access_token({"sub": "user-2"})
        fake_db = self._make_db_session(user_obj=user, membership_obj=membership)

        with patch.object(chat_module, "SessionLocal", return_value=fake_db):
            client = TestClient(app)
            with client.websocket_connect(f"/api/v1/ws/team-1?token={token}") as ws:
                presence_msg = ws.receive_json()
                self.assertEqual(presence_msg["type"], "presence")
                history_msg = ws.receive_json()
                self.assertEqual(history_msg["type"], "history")
                self.assertEqual(history_msg["messages"], [])


class TestDemoResetProtection(unittest.TestCase):
    def test_demo_reset_rejects_non_demo_email(self):
        from app.api.v1.demo import reset_demo_account, ResetDemoRequest
        with self.assertRaises(HTTPException) as ctx:
            reset_demo_account(ResetDemoRequest(email="other@example.com"), db=MagicMock())
        self.assertEqual(ctx.exception.status_code, 403)

    def test_demo_reset_cooldown_blocks_rapid_calls(self):
        from app.api.v1 import demo as demo_module
        demo_module._last_reset_ts = time.monotonic()
        with self.assertRaises(HTTPException) as ctx:
            demo_module.reset_demo_account(
                demo_module.ResetDemoRequest(email=demo_module.OFFICIAL_DEMO_EMAIL),
                db=MagicMock(),
            )
        self.assertEqual(ctx.exception.status_code, 429)
        demo_module._last_reset_ts = 0.0

    def test_demo_reset_disabled_flag(self):
        from app.api.v1 import demo as demo_module
        with patch.object(demo_module.settings, "enable_demo_reset", False):
            with self.assertRaises(HTTPException) as ctx:
                demo_module.reset_demo_account(
                    demo_module.ResetDemoRequest(email=demo_module.OFFICIAL_DEMO_EMAIL),
                    db=MagicMock(),
                )
            self.assertEqual(ctx.exception.status_code, 403)


class TestAIRuntimeFixes(unittest.TestCase):
    def test_explain_team_match_unpacks_4_tuple(self):
        from app.api.v1.ai import explain_team_match
        from app.models.user import Skill, User, UserSkill
        from app.schemas.ai import TeamMatchExplainRequest

        fake_user = User(
            id="u1",
            name="Alice",
            username="alice",
            email="alice@example.com",
            hashed_password="test-password-placeholder",
            user_skills=[UserSkill(skill=Skill(name="Python"))],
        )
        fake_target = User(
            id="u2",
            name="Bob",
            username="bob",
            email="bob@example.com",
            hashed_password="test-password-placeholder",
            user_skills=[UserSkill(skill=Skill(name="React"))],
        )

        fake_db = MagicMock()
        fake_db.query.return_value.options.return_value.filter.return_value.first.side_effect = [
            fake_user,
            fake_target,
        ]

        with patch("app.api.v1.ai.AICacheService.get_cached_response", return_value=None), \
             patch("app.api.v1.ai.AILimitService.check_limit"), \
             patch("app.api.v1.ai.AILimitService.increment_usage"), \
             patch("app.api.v1.ai.AICacheService.set_cached_response"), \
             patch("app.api.v1.ai.TeamMatchService.calculate_match", return_value=(88, ["Common skills"], "Frontend Developer", {"compatibility_level": "Strong Match"})), \
             patch("app.api.v1.ai.generate_match_explanation", return_value="Great complementary match."):
            res = asyncio.run(
                explain_team_match(
                    TeamMatchExplainRequest(target_user_id="u2"),
                    db=fake_db,
                    current_user=fake_user,
                )
            )
        self.assertEqual(res.ai_explanation, "Great complementary match.")
        self.assertEqual(res.target_user_id, "u2")

    def test_gemini_project_idea_includes_skills_theme_team_size(self):
        from app.services import gemini_service

        mock_resp = SimpleNamespace(
            text='{"title":"EcoTrack","problem_statement":"Waste tracking","solution":"AI bin","key_features":["Vision"],"tech_stack":["React","FastAPI"]}'
        )
        with patch.object(gemini_service.client.models, "generate_content", return_value=mock_resp) as mock_gen:
            out = gemini_service.generate_project_idea(
                domain="Sustainability",
                difficulty="Intermediate",
                skills=["React", "FastAPI", "OpenCV"],
                theme="Green Campus",
                team_size=4,
            )
        self.assertIsInstance(out, ProjectIdeaResponse)
        prompt_sent = mock_gen.call_args.kwargs["contents"]
        self.assertIn("React, FastAPI, OpenCV", prompt_sent)
        self.assertIn("Green Campus", prompt_sent)
        self.assertIn("4", prompt_sent)

    def test_ai_service_forwards_all_request_fields(self):
        from app.services.ai_service import AIService

        req = ProjectIdeaRequest(
            domain="EdTech",
            skills=["Python", "React"],
            theme="Accessible Learning",
            team_size=3,
            difficulty="Beginner",
        )
        expected = ProjectIdeaResponse(
            title="EduBuddy",
            problem_statement="P",
            solution="S",
            key_features=["F1"],
            tech_stack=["Python", "React"],
        )

        with patch("app.services.ai_service.AICacheService.get_cached_response", return_value=None), \
             patch("app.services.ai_service.AILimitService.check_limit"), \
             patch("app.services.ai_service.AILimitService.increment_usage"), \
             patch("app.services.ai_service.AICacheService.set_cached_response"), \
             patch("app.services.ai_service.generate_project_idea", return_value=expected) as mock_gen:
            res = asyncio.run(AIService.generate_project_idea(MagicMock(), req, "u1"))

        self.assertEqual(res.title, "EduBuddy")
        mock_gen.assert_called_once_with(
            domain="EdTech",
            difficulty="Beginner",
            skills=["Python", "React"],
            theme="Accessible Learning",
            team_size=3,
        )


class TestTeamMatchExplainEndpoint(unittest.TestCase):
    def _setup_overrides(self, fake_user, fake_db):
        app.dependency_overrides[get_current_user] = lambda: fake_user
        app.dependency_overrides[get_db] = lambda: fake_db

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_cors_preflight_allows_dev_and_prod_origins(self):
        client = TestClient(app)
        for origin in ["http://localhost:5173", "https://b-2-b2-h.vercel.app", "https://b2-b2-h.vercel.app"]:
            res = client.options(
                "/api/v1/ai/team-match/explain",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization,content-type",
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers.get("access-control-allow-origin"), origin)

    def test_explain_requires_authentication(self):
        client = TestClient(app)
        res = client.post(
            "/api/v1/ai/team-match/explain",
            json={"target_user_id": "u2"},
            headers={"Origin": "http://localhost:5173"},
        )
        self.assertIn(res.status_code, (401, 403))
        self.assertEqual(res.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_explain_success_via_http_with_cors(self):
        fake_user = SimpleNamespace(
            id="u1",
            name="Alice",
            user_skills=[SimpleNamespace(skill=SimpleNamespace(name="Python"))],
        )
        fake_target = SimpleNamespace(
            id="u2",
            name="Bob",
            user_skills=[SimpleNamespace(skill=SimpleNamespace(name="React"))],
        )
        fake_db = MagicMock()
        fake_db.query.return_value.options.return_value.filter.return_value.first.side_effect = [
            fake_user,
            fake_target,
        ]
        self._setup_overrides(fake_user, fake_db)
        client = TestClient(app)

        with patch("app.api.v1.ai.AICacheService.get_cached_response", return_value=None), \
             patch("app.api.v1.ai.AILimitService.check_limit"), \
             patch("app.api.v1.ai.AILimitService.increment_usage"), \
             patch("app.api.v1.ai.AICacheService.set_cached_response"), \
             patch("app.api.v1.ai.TeamMatchService.calculate_match", return_value=(85, ["Skill match"], "Frontend Developer", {})), \
             patch("app.api.v1.ai.generate_match_explanation", return_value="Strong complementary stack."):
            res = client.post(
                "/api/v1/ai/team-match/explain",
                json={"target_user_id": "u2"},
                headers={"Origin": "http://localhost:5173"},
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("access-control-allow-origin"), "http://localhost:5173")
        self.assertEqual(res.json()["ai_explanation"], "Strong complementary stack.")

    def test_explain_gemini_failure_preserves_cors_header(self):
        fake_user = SimpleNamespace(
            id="u1",
            name="Alice",
            user_skills=[SimpleNamespace(skill=SimpleNamespace(name="Python"))],
        )
        fake_target = SimpleNamespace(
            id="u2",
            name="Bob",
            user_skills=[SimpleNamespace(skill=SimpleNamespace(name="React"))],
        )
        fake_db = MagicMock()
        fake_db.query.return_value.options.return_value.filter.return_value.first.side_effect = [
            fake_user,
            fake_target,
        ]
        self._setup_overrides(fake_user, fake_db)
        client = TestClient(app)

        with patch("app.api.v1.ai.AICacheService.get_cached_response", return_value=None), \
             patch("app.api.v1.ai.AILimitService.check_limit"), \
             patch("app.api.v1.ai.TeamMatchService.calculate_match", return_value=(85, ["Skill match"], "Frontend Developer", {})), \
             patch("app.api.v1.ai.generate_match_explanation", side_effect=RuntimeError("Gemini API down")):
            res = client.post(
                "/api/v1/ai/team-match/explain",
                json={"target_user_id": "u2"},
                headers={"Origin": "http://localhost:5173"},
            )

        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.headers.get("access-control-allow-origin"), "http://localhost:5173")
        self.assertIn("Failed to generate match explanation", res.json()["detail"])


class TestProjectIdeaRetryAndErrors(unittest.TestCase):
    def tearDown(self):
        app.dependency_overrides.clear()

    def test_503_then_success_retries_and_charges_quota_once(self):
        from google.genai.errors import ServerError
        from app.services import gemini_service
        from app.services.ai_service import AIService

        ok_resp = SimpleNamespace(
            text='{"title":"HackFlow","problem_statement":"P","solution":"S","key_features":["F1"],"tech_stack":["React","FastAPI"]}'
        )
        err_503 = ServerError(503, {"error": {"message": "overloaded", "status": "UNAVAILABLE"}})

        with patch.object(gemini_service.client.models, "generate_content", side_effect=[err_503, ok_resp]) as mock_gen, \
             patch("app.services.gemini_service.time.sleep") as mock_sleep, \
             patch("app.services.ai_service.AICacheService.get_cached_response", return_value=None), \
             patch("app.services.ai_service.AILimitService.check_limit"), \
             patch("app.services.ai_service.AILimitService.increment_usage") as mock_inc, \
             patch("app.services.ai_service.AICacheService.set_cached_response"):
            req = ProjectIdeaRequest(domain="EdTech", skills=["React", "FastAPI"])
            res = asyncio.run(AIService.generate_project_idea(MagicMock(), req, "u1"))

        self.assertEqual(res.title, "HackFlow")
        self.assertEqual(mock_gen.call_count, 2)
        mock_sleep.assert_called_once()
        mock_inc.assert_called_once_with(ANY, "u1", "project_generator")

    def test_all_503_attempts_fail_returns_controlled_503_without_charging_quota(self):
        from google.genai.errors import ServerError
        from app.services import gemini_service

        err_503 = ServerError(503, {"error": {"message": "overloaded", "status": "UNAVAILABLE"}})
        fake_user = SimpleNamespace(id="u1", name="Alice", is_active=True)
        app.dependency_overrides[get_current_user] = lambda: fake_user
        app.dependency_overrides[get_db] = lambda: MagicMock()
        client = TestClient(app)

        with patch.object(gemini_service.client.models, "generate_content", side_effect=[err_503, err_503, err_503]) as mock_gen, \
             patch("app.services.gemini_service.time.sleep"), \
             patch("app.services.ai_service.AICacheService.get_cached_response", return_value=None), \
             patch("app.services.ai_service.AILimitService.check_limit"), \
             patch("app.services.ai_service.AILimitService.increment_usage") as mock_inc, \
             patch("app.services.ai_service.AICacheService.set_cached_response"):
            res = client.post(
                "/api/v1/ai/project-idea",
                json={"domain": "FinTech", "skills": ["Python", "React"]},
                headers={"Origin": "http://localhost:5173"},
            )

        self.assertEqual(res.status_code, 503)
        self.assertEqual(mock_gen.call_count, 3)
        mock_inc.assert_not_called()
        self.assertIn("temporarily busy", res.json()["detail"].lower())

    def test_permanent_auth_error_is_not_retried(self):
        from google.genai.errors import ClientError
        from app.services import gemini_service

        err_401 = ClientError(401, {"error": {"message": "API key invalid", "status": "UNAUTHENTICATED"}})
        fake_user = SimpleNamespace(id="u1", name="Alice", is_active=True)
        app.dependency_overrides[get_current_user] = lambda: fake_user
        app.dependency_overrides[get_db] = lambda: MagicMock()
        client = TestClient(app)

        with patch.object(gemini_service.client.models, "generate_content", side_effect=err_401) as mock_gen, \
             patch("app.services.gemini_service.time.sleep") as mock_sleep, \
             patch("app.services.ai_service.AICacheService.get_cached_response", return_value=None), \
             patch("app.services.ai_service.AILimitService.check_limit"), \
             patch("app.services.ai_service.AILimitService.increment_usage") as mock_inc:
            res = client.post(
                "/api/v1/ai/project-idea",
                json={"domain": "HealthTech", "skills": ["Python"]},
            )

        self.assertEqual(res.status_code, 502)
        self.assertEqual(mock_gen.call_count, 1)
        mock_sleep.assert_not_called()
        mock_inc.assert_not_called()
        self.assertNotIn("API key", res.json()["detail"])

    def test_project_idea_success_unchanged(self):
        from app.services import gemini_service

        ok_resp = SimpleNamespace(
            text='{"title":"MediSync","problem_statement":"P","solution":"S","key_features":["F1"],"tech_stack":["Python","FastAPI"]}'
        )
        fake_user = SimpleNamespace(id="u1", name="Alice", is_active=True)
        app.dependency_overrides[get_current_user] = lambda: fake_user
        app.dependency_overrides[get_db] = lambda: MagicMock()
        client = TestClient(app)

        with patch.object(gemini_service.client.models, "generate_content", return_value=ok_resp), \
             patch("app.services.ai_service.AICacheService.get_cached_response", return_value=None), \
             patch("app.services.ai_service.AILimitService.check_limit"), \
             patch("app.services.ai_service.AILimitService.increment_usage") as mock_inc, \
             patch("app.services.ai_service.AICacheService.set_cached_response"):
            res = client.post(
                "/api/v1/ai/project-idea",
                json={"domain": "HealthTech", "skills": ["Python", "FastAPI"], "team_size": 4},
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["title"], "MediSync")
        mock_inc.assert_called_once()


class TestDatabaseURLNormalization(unittest.TestCase):
    def test_postgres_and_postgresql_urls_use_psycopg2(self):
        from sqlalchemy.engine import make_url

        for raw in [
            "postgres://user:pass@localhost:5432/mydb",
            "postgresql://user:pass@localhost:5432/mydb",
            "postgresql+psycopg2://user:pass@localhost:5432/mydb",
        ]:
            cfg = Settings(_env_file=None, database_url=raw)
            self.assertTrue(cfg.database_url.startswith("postgresql+psycopg2://"))
            dialect = make_url(cfg.database_url).get_dialect()
            self.assertEqual(dialect.__module__, "sqlalchemy.dialects.postgresql.psycopg2")

    def test_sqlite_url_unchanged(self):
        cfg = Settings(_env_file=None, database_url="sqlite:///./local.db")
        self.assertEqual(cfg.database_url, "sqlite:///./local.db")


if __name__ == "__main__":
    unittest.main()
