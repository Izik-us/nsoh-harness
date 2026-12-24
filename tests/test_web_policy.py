import pytest

from nsoh.web.policy import (
    HostRateLimiter,
    display_host,
    guard_exfiltration,
    host_matches,
    is_safe_ip,
    normalize_url,
)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_normalize_url_allows_http_schemes(scheme):
    assert normalize_url(f"{scheme}://example.test/path") == f"{scheme}://example.test/path"


@pytest.mark.parametrize("scheme", ["ftp", "file", "gopher", "javascript"])
def test_normalize_url_rejects_non_http_schemes(scheme):
    with pytest.raises(ValueError, match="scheme"):
        normalize_url(f"{scheme}:example.test/path")


def test_normalize_url_rejects_userinfo():
    with pytest.raises(ValueError, match="userinfo"):
        normalize_url("https://user:pass@example.test/path")


def test_display_host_shows_unicode_and_punycode():
    assert display_host("xn--bcher-kva.example") == (
        "bücher.example (xn--bcher-kva.example)"
    )


def test_normalize_url_enforces_2000_character_limit():
    prefix = "https://example.test/"
    assert len(normalize_url(prefix + "a" * (2000 - len(prefix)))) == 2000
    with pytest.raises(ValueError, match="2000"):
        normalize_url(prefix + "a" * (2001 - len(prefix)))


def test_normalize_url_strips_fragment():
    assert normalize_url("https://example.test/path#section") == "https://example.test/path"


def test_normalize_url_strips_tracking_parameters():
    assert normalize_url(
        "https://example.test/path?keep=1&utm_source=mail&fbclid=fb&gclid=g"
        "&mc_cid=c&mc_eid=e"
    ) == "https://example.test/path?keep=1"


def test_guard_exfiltration_blocks_environment_secrets_without_echoing(monkeypatch):
    secret = "env-test-secret-value-123"
    monkeypatch.setenv("NSOH_TEST_SECRET_TOKEN", secret)
    with pytest.raises(ValueError) as exc:
        guard_exfiltration(f"https://example.test/?value={secret}")
    assert "environment" in str(exc.value).lower()
    assert secret not in str(exc.value)


@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + "a" * 36,
        "github_pat_" + "a" * 24,
        "sk-" + "a" * 24,
        "AKIA" + "A" * 16,
        "xoxb-" + "a" * 20,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue123",
        "-----BEGIN PRIVATE KEY-----",
    ],
)
def test_guard_exfiltration_blocks_common_token_shapes(token):
    with pytest.raises(ValueError, match="token"):
        guard_exfiltration(f"https://example.test/?value={token}")


def test_guard_exfiltration_blocks_sensitive_paths():
    with pytest.raises(ValueError, match="sensitive path"):
        guard_exfiltration("https://example.test/.env")


def test_guard_exfiltration_blocks_verbatim_text_from_read_files():
    read_text = "Distinctive source text for a confidential local file: " + "x" * 80
    copied_run = read_text[12:72]
    with pytest.raises(ValueError, match="previously read"):
        guard_exfiltration(
            f"https://example.test/?value={copied_run}",
            read_texts=[read_text],
        )


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "::1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.1.1",
        "169.254.169.254",
        "fe80::1",
        "100.64.0.1",
        "224.0.0.1",
        "ff02::1",
        "240.0.0.1",
        "0.0.0.0",
        "::",
        "::ffff:8.8.8.8",
        "2002:0808:0808::1",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
        "2130706433",
        "0177.0.0.1",
        "0x7f000001",
    ],
)
def test_is_safe_ip_rejects_non_public_and_ambiguous_addresses(address):
    assert not is_safe_ip(address)


def test_is_safe_ip_allows_public_addresses():
    assert is_safe_ip("8.8.8.8")
    assert is_safe_ip("2606:4700:4700::1111")


def test_host_matches_domain_suffix_without_substring_matches():
    assert host_matches("api.python.org", "python.org")
    assert host_matches("python.org", "python.org")
    assert not host_matches("python.org.evil.com", "python.org")


def test_host_rate_limiter_enforces_one_second_per_host():
    now = [0.0]
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    limiter = HostRateLimiter(clock=lambda: now[0], sleep=sleep)
    limiter.wait("example.com")
    limiter.wait("example.com")
    limiter.wait("EXAMPLE.COM")
    limiter.wait("other.example")

    assert delays == [1.0, 1.0]
