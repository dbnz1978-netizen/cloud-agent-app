from __future__ import annotations

import base64

import pytest

from app.sandbox.shared_service import _normalise_handler_config


def _config(url: str, domain: str = "site.example") -> dict:
    encoded_domain = base64.b64encode(domain.encode("utf-8")).decode("ascii")
    key = f'{"a" * 64}.{encoded_domain}.{"b" * 64}'
    return {"api_key": key, "domain": domain, "url": url}


@pytest.mark.parametrize(
    "path",
    (
        "/cloud-agent/handler.php",
        "/handler.php",
    ),
)
def test_handler_config_accepts_namespaced_and_legacy_https_endpoints(path: str):
    domain = "site.example"
    url = f"https://{domain}{path}"

    result = _normalise_handler_config(_config(url, domain))

    assert result["domain"] == domain
    assert result["url"] == url
    assert result["api_key"].endswith("." + "b" * 64)


@pytest.mark.parametrize(
    "url",
    (
        "http://site.example/cloud-agent/handler.php",
        "https://other.example/cloud-agent/handler.php",
        "https://site.example:8443/cloud-agent/handler.php",
        "https://site.example/other/handler.php",
        "https://site.example/cloud-agent/handler.php?debug=1",
        "https://site.example/cloud-agent/handler.php#fragment",
        "https://user:pass@site.example/cloud-agent/handler.php",
    ),
)
def test_handler_config_rejects_unapproved_endpoint_variants(url: str):
    with pytest.raises(ValueError):
        _normalise_handler_config(_config(url))
