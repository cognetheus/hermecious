"""P1.2 DATA-08 URL screening (pure): encoded IP hosts and secret-bearing query parameters."""

import pytest

from app.accounts import policy


@pytest.mark.parametrize(
    "url",
    [
        "https://127.1/",  # short form: 127.0.0.1
        "https://0x7f.0.0.1/",  # hex label: 127.0.0.1
        "https://0177.0.0.1/",  # octal label: 127.0.0.1
        "https://2130706433/",  # single decimal: 127.0.0.1
        "https://169.254.43518/latest",  # short form: 169.254.169.254
        "https://10.1/",  # short form: 10.0.0.1
        "https://1.2.3.4.5/",  # numeric last label, not an address
        "https://127.0.0.1%2e/",  # percent-encoded host
        "http://169.254.169.254%2e/latest",
        "https://[::ffff:127.0.0.1]/",  # IPv4-mapped loopback
        "https://[::127.0.0.1]/",  # IPv4-compatible loopback
        "https://[fe80::1%25eth0]/",  # zone ID
        "https://169.254.169.254/latest",
        "https://[::1]/",
    ],
)
def test_encoded_or_internal_ip_hosts_are_refused(url: str) -> None:
    with pytest.raises(policy.PolicyViolation, match="private or internal"):
        policy.screen_url(url, "first_party_website")


@pytest.mark.parametrize(
    "url",
    [
        "https://a.example/?client_secret=abc",
        "https://a.example/?refresh_token=abc",
        "https://a.example/?api-key=abc",
        "https://a.example/?access_key=abc",
        "https://a.example/?private_token=abc",
        "https://a.example/?jwt=abc",
        "https://a.example/?X-Amz-Credential=abc",
        "https://a.example/?X-Amz-Security-Token=abc",
        "https://a.example/?user_password=abc",
        "https://a.example/?a=1;token=abc",  # ';' separator
        "https://a.example/?token=abc",
    ],
)
def test_secret_bearing_query_parameters_are_refused(url: str) -> None:
    with pytest.raises(policy.PolicyViolation, match="secret-bearing"):
        policy.screen_url(url, "first_party_website")


@pytest.mark.parametrize(
    "url",
    [
        "https://8.8.8.8/",
        "https://[2606:4700::1111]/",
        "https://123.example/",
        "https://crescent-valley.example/admissions?page_id=3&lang=en",
        "https://crescent-valley.example/?monkey=1&keyword=2",
    ],
)
def test_ordinary_public_urls_are_kept(url: str) -> None:
    assert policy.screen_url(url, "first_party_website") == url
