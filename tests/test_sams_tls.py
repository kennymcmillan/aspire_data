"""sports.aspire.qa serves no intermediate since its 2026-12-05 renewal; SamsClient must carry it."""
import certifi

from aspire_data.sams import SamsClient, sams_ssl_context

G5 = {"countryName": "US", "organizationName": "DigiCert, Inc.",
      "commonName": "DigiCert G5 TLS RSA4096 SHA384 2021 CA1"}


def _subjects(ctx):
    ctx = getattr(ctx, "_ctx", ctx)  # truststore wraps a stdlib context; on Linux OpenSSL verifies with it
    return [dict(x[0] for x in c["subject"]) for c in ctx.get_ca_certs()]


def test_context_trusts_the_g5_intermediate():
    assert G5 not in _subjects(__import__("ssl").create_default_context(cafile=certifi.where()))
    assert G5 in _subjects(sams_ssl_context())


def test_client_uses_the_sams_context(monkeypatch):
    seen = {}
    real = __import__("httpx").Client
    monkeypatch.setattr("aspire_data.sams.httpx.Client", lambda **kw: seen.update(kw) or real(**kw))
    SamsClient(base_url="https://example.invalid", client_id="x", client_secret="y")
    assert G5 in _subjects(seen["verify"])
