"""truststore 0.10.4 could leave its shared SSLContext at CERT_NONE after parallel connects,
so every later HTTPS call skipped certificate checks (found 2026-12-05 on the expired SAMS cert)."""
import importlib.metadata as md

import pytest


def test_truststore_is_race_free_version():
    try:
        v = md.version("truststore")
    except md.PackageNotFoundError:
        pytest.skip("truststore not installed")
    assert tuple(int(p) for p in v.split(".")[:3]) >= (0, 10, 5), v
