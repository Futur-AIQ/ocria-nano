import pytest
from pydantic import ValidationError

from app.core.settings import ApiSettings
from tests.conftest import SECRETS, make_settings


def test_missing_secret_stops_start_up(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SECRETS:
        monkeypatch.delenv(name.upper(), raising=False)
    with pytest.raises(ValidationError) as error:
        ApiSettings(_env_file=None)
    assert {e["loc"][0] for e in error.value.errors()} == set(SECRETS)


def test_connection_urls_escape_special_characters() -> None:
    settings = make_settings(postgres_password="p@ss/w:rd", redis_password="r@d/is")
    assert settings.database_url.password == "p@ss/w:rd"
    assert settings.database_url.host == "localhost"
    assert settings.redis_url == "redis://default:r%40d%2Fis@localhost:6379/0"


def test_repr_hides_secrets() -> None:
    settings = make_settings()
    assert not [value for value in SECRETS.values() if value in repr(settings)]
