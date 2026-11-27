import pytest

from ivp_indexer.config import Settings


def test_empty_optional_environment_values():
    settings = Settings(_env_file=None, api_key="key", database_url="", scheduler_misfire_grace_seconds="")
    assert settings.database_url is None and settings.scheduler_misfire_grace_seconds is None


@pytest.mark.parametrize(
    "values",
    [
        {"api_key": ""},
        {"chunk_size": 100, "chunk_overlap": 100},
        {"allowlist_mode": "invalid"},
        {"enable_yandex_mirror": True},
    ],
)
def test_invalid_config_fails_at_startup(values):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **{"api_key": "key", **values})
