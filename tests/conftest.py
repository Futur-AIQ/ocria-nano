import pytest

from app.core.settings import ApiSettings

SECRETS = {
    "postgres_password": "pg-secret-value",
    "redis_password": "redis-secret-value",
    "s3_access_key": "s3-access-value",
    "s3_secret_key": "s3-secret-value",
    "document_password_key": "document-password-key-for-tests-only",
    "api_key_pepper": "api-key-pepper-for-tests-only-0123456789",
}


def make_settings(**overrides: object) -> ApiSettings:
    return ApiSettings(_env_file=None, **{**SECRETS, **overrides})


@pytest.fixture
def settings() -> ApiSettings:
    """Points at ports where nothing listens, so unit tests cannot reach a real service."""
    return make_settings(
        postgres_port=1,
        redis_port=1,
        s3_endpoint_url="http://127.0.0.1:1",
        readiness_timeout_seconds=2,
    )
