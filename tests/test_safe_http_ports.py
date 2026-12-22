"""Server-side fetches only use web ports below 1024 (the documented policy), plus high ports that are not internal."""

from __future__ import annotations

import pytest

from app.services.safe_http import UnsafeURL, check_url_syntax


@pytest.mark.parametrize("url", ["http://example.com", "https://example.com", "http://example.com:8080/x",
                                 "https://example.com:8443", "https://example.com:9443/api"])
def test_web_ports_and_ordinary_high_ports_are_allowed(url):
    check_url_syntax(url)


@pytest.mark.parametrize("url", ["http://example.com:21", "http://example.com:53", "http://example.com:587",
                                 "http://example.com:1024", "http://example.com:25", "http://example.com:6379",
                                 "http://example.com:8777"])
def test_other_low_ports_and_internal_ports_are_refused(url):
    with pytest.raises(UnsafeURL, match="port"):
        check_url_syntax(url)
