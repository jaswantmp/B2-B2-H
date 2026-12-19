#backend/app/services/gemini_service.py

from google import genai
from google.genai import types
from google.genai.errors import APIError, ClientError, ServerError
from dotenv import load_dotenv
import os
import time
import random
import logging
from datetime import datetime
from app.schemas.ai import ProjectIdeaResponse

load_dotenv()

logger = logging.getLogger(__name__)

TRANSIENT_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# Disable SDK-level hidden 5-attempt retries so our bounded retry policy is the single source of truth.
client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY"),
    http_options=types.HttpOptions(
        timeout=15_000,
        retry_options=types.HttpRetryOptions(attempts=1),
    ),
)


class GeminiQuotaExceededException(Exception):
    pass


class GeminiTransientException(Exception):
    def __init__(self, message: str = "Gemini AI service is temporarily unavailable.", status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def _call_gemini_with_retry(
    call_fn,
    *,
    feature_name: str,
    max_attempts: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 4.0,
    max_total_seconds: float = 12.0,
):
    """
    Execute a Gemini SDK call with bounded exponential backoff + jitter on transient errors only.
    Never retries permanent 4xx errors (e.g. 400, 401, 403, 404).
    """
    deadline = time.monotonic() + max_total_seconds
    last_exc = None

    for attempt in range(1, max_attempts + 1):
        try:
            return call_fn()
        except APIError as e:
            last_exc = e
            code = getattr(e, "code", None)
            if code not in TRANSIENT_STATUS_CODES:
                logger.error(
                    f"[GEMINI PERMANENT ERROR] feature_name={feature_name} code={code} "
                    f"timestamp={datetime.utcnow().isoformat()}"
                )
                raise

            remaining = deadline - time.monotonic()
            if attempt >= max_attempts or remaining <= 0.05:
                break

            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.5)
            sleep_for = min(remaining, delay + jitter)
            logger.warning(
                f"[GEMINI TRANSIENT RETRY] feature_name={feature_name} code={code} "
                f"attempt={attempt}/{max_attempts} sleep={sleep_for:.2f}s"
            )
            time.sleep(sleep_for)
        except (TimeoutError, ConnectionError) as e:
            last_exc = e
            remaining = deadline - time.monotonic()
            if attempt >= max_attempts or remaining <= 0.05:
                break

            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.5)
            sleep_for = min(remaining, delay + jitter)
            logger.warning(
                f"[GEMINI NETWORK RETRY] feature_name={feature_name} err={type(e).__name__} "
                f"attempt={attempt}/{max_attempts} sleep={sleep_for:.2f}s"
            )
            time.sleep(sleep_for)

    code = getattr(last_exc, "code", None)
    if code == 429:
        logger.error(
            f"[GEMINI QUOTA EXHAUSTED] feature_name={feature_name} "
            f"timestamp={datetime.utcnow().isoformat()}"
        )
        raise GeminiQuotaExceededException("Gemini API quota exceeded.") from last_exc

    logger.error(
        f"[GEMINI TRANSIENT EXHAUSTED] feature_name={feature_name} code={code} "
        f"timestamp={datetime.utcnow().isoformat()}"
    )
    raise GeminiTransientException(
        "AI service is temporarily overloaded. Please try again in a moment.",
        status_code=503,
    ) from last_exc

def generate_project_idea(
    domain: str,
    difficulty: str,
    skills: list[str] | None = None,
    theme: str | None = None,
    team_size: int | None = None,
) -> ProjectIdeaResponse:
    skills_text = ", ".join(s.strip() for s in (skills or []) if isinstance(s, str) and s.strip()) or "Any"
    theme_text = theme.strip() if isinstance(theme, str) and theme.strip() else "General"
    team_size_text = str(team_size) if team_size else "Flexible"

    prompt = f"""
    Generate a hackathon project idea tailored to these team constraints:

    Domain: {domain}
    Difficulty: {difficulty}
    Team Skills: {skills_text}
    Hackathon Theme: {theme_text}
    Target Team Size: {team_size_text}
    """

    try:
        response = _call_gemini_with_retry(
            lambda: client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ProjectIdeaResponse,
                ),
            ),
            feature_name="project_generator",
        )
        logger.info(
            f"[GEMINI CALL SUCCESS] feature_name=project_generator "
            f"timestamp={datetime.utcnow().isoformat()}"
        )
        return ProjectIdeaResponse.model_validate_json(response.text)
    except (GeminiQuotaExceededException, GeminiTransientException):
        raise
    except APIError as e:
        logger.error(f"Gemini API error (code={getattr(e, 'code', None)}) in project_generator")
        raise
    except Exception as e:
        logger.error(f"Gemini API general error in project_generator: {type(e).__name__}")
        raise


def generate_match_explanation(
    user_name: str,
    user_skills: list[str],
    candidate_name: str,
    candidate_skills: list[str],
    compatibility_score: int
) -> str:
    """
    Use Gemini to generate a concise team matching explanation.
    """
    prompt = f"""
    Explain why these two builders are a good hackathon match.

    User: {user_name}
    Skills: {user_skills}

    Candidate: {candidate_name}
    Skills: {candidate_skills}

    Compatibility Score: {compatibility_score}%

    Describe:
    1. Strengths
    2. Collaboration advantages
    3. Possible skill gaps

    Keep the response under 100 words.
    """

    try:
        response = _call_gemini_with_retry(
            lambda: client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
            ),
            feature_name="team_matcher",
        )
        explanation = (response.text or "").strip()
        if not explanation:
            raise RuntimeError("Gemini returned an empty match explanation.")
        logger.info(
            f"[GEMINI CALL SUCCESS] feature_name=team_matcher "
            f"timestamp={datetime.utcnow().isoformat()}"
        )
        return explanation
    except (GeminiQuotaExceededException, GeminiTransientException):
        raise
    except APIError as e:
        logger.error(f"Gemini API error (code={getattr(e, 'code', None)}) in team_matcher")
        raise
    except Exception as e:
        logger.error(f"Failed to generate match explanation for user {user_name} and candidate {candidate_name}: {type(e).__name__}", exc_info=True)
        raise