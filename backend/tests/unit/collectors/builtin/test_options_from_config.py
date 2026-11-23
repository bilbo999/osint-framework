"""B8: numeric limits of the built-in collectors come from collectors.yaml, never from literals."""

from __future__ import annotations

import pytest

from app.collectors.builtin._support import required_int
from app.collectors.errors import CollectorContractError
from app.core.config import AppConfig

LIMITS = {
    "http_technologies": ["max_redirects", "max_body_bytes"],
    "crtsh": ["max_results"],
    "tls_certificate": ["port"],
    "hibp_breaches": ["old_breach_years"],
}


@pytest.mark.parametrize(("collector", "keys"), LIMITS.items())
def test_the_shipped_yaml_states_every_limit(
    app_config: AppConfig, collector: str, keys: list[str]
) -> None:
    options = app_config.collectors.resolve(collector).options
    for key in keys:
        assert required_int(options, key) > 0


def test_a_missing_limit_fails_visibly_instead_of_using_a_hidden_default() -> None:
    with pytest.raises(CollectorContractError, match="max_results"):
        required_int({}, "max_results")
    with pytest.raises(CollectorContractError):
        required_int({"max_results": "2000"}, "max_results")
    with pytest.raises(CollectorContractError):
        required_int({"max_results": True}, "max_results")
    assert required_int({"max_results": 7}, "max_results") == 7
