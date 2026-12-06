from __future__ import annotations

import ipaddress
import ssl
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from gunther.mobile_gateway_pki import (
    MobileGatewayPkiStateError,
    ensure_mobile_gateway_pki,
    leaf_needs_renewal,
    normalize_public_https_origin,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _public_key_bytes(path: Path) -> bytes:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    return key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def test_creates_strict_files_and_ssl_context(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    material = ensure_mobile_gateway_pki(
        storage,
        hostname="Gunther-Studio.local.",
        private_ip_addresses=["192.168.50.8"],
    )

    assert _mode(storage) == 0o700
    assert _mode(material.ca_private_key_path) == 0o600
    assert _mode(material.server_private_key_path) == 0o600
    assert _mode(material.ca_certificate_path) == 0o644
    assert _mode(material.server_certificate_path) == 0o644
    assert material.ca_certificate_pem.startswith("-----BEGIN CERTIFICATE-----")
    assert material.server_certificate_pem.startswith("-----BEGIN CERTIFICATE-----")
    assert len(material.ca_sha256_fingerprint.split(":")) == 32
    assert len(material.server_sha256_fingerprint.split(":")) == 32
    assert isinstance(material.create_server_ssl_context(), ssl.SSLContext)


def test_restart_preserves_ca_and_server_identity(tmp_path: Path) -> None:
    arguments = {
        "hostname": "gunther-studio.local",
        "private_ip_addresses": ["10.0.0.4", "192.168.1.9"],
    }
    first = ensure_mobile_gateway_pki(tmp_path / "pki", **arguments)
    first_ca_key = first.ca_private_key_path.read_bytes()
    first_server_key = first.server_private_key_path.read_bytes()

    restarted = ensure_mobile_gateway_pki(tmp_path / "pki", **arguments)

    assert restarted.ca_sha256_fingerprint == first.ca_sha256_fingerprint
    assert restarted.server_sha256_fingerprint == first.server_sha256_fingerprint
    assert restarted.ca_private_key_path.read_bytes() == first_ca_key
    assert restarted.server_private_key_path.read_bytes() == first_server_key


def test_server_san_contains_normalized_hostname_and_private_ips(tmp_path: Path) -> None:
    material = ensure_mobile_gateway_pki(
        tmp_path / "pki",
        hostname="Gunther-Studio.LOCAL",
        private_ip_addresses=["fd00::20", "192.168.1.20", "192.168.1.20"],
    )
    certificate = x509.load_pem_x509_certificate(material.server_certificate_path.read_bytes())
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

    assert san.get_values_for_type(x509.DNSName) == ["gunther-studio.local"]
    assert certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
        "gunther-studio.local"
    )
    assert san.get_values_for_type(x509.IPAddress) == [
        ipaddress.ip_address("192.168.1.20"),
        ipaddress.ip_address("fd00::20"),
    ]
    assert material.dns_names == ("gunther-studio.local",)
    assert material.ip_addresses == ("192.168.1.20", "fd00::20")


def test_san_change_reissues_only_server_certificate(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    first = ensure_mobile_gateway_pki(
        storage,
        hostname="gunther.local",
        private_ip_addresses=["192.168.1.5"],
    )
    first_ca_key = first.ca_private_key_path.read_bytes()
    first_server_key_public = _public_key_bytes(first.server_private_key_path)

    changed = ensure_mobile_gateway_pki(
        storage,
        hostname="gunther.local",
        private_ip_addresses=["192.168.1.6", "10.0.0.7"],
    )

    assert changed.ca_sha256_fingerprint == first.ca_sha256_fingerprint
    assert changed.ca_private_key_path.read_bytes() == first_ca_key
    assert changed.server_sha256_fingerprint != first.server_sha256_fingerprint
    assert _public_key_bytes(changed.server_private_key_path) == first_server_key_public
    assert changed.ip_addresses == ("10.0.0.7", "192.168.1.6")


def test_relay_leaf_has_normalized_dns_sans_without_lan_ips(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    material = ensure_mobile_gateway_pki(
        storage,
        hostname="Gunther.local",
        private_ip_addresses=(),
        extra_dns_names=("Relay.Example.NET.", "Bücher.Example.NET", "relay.example.net"),
    )
    certificate = x509.load_pem_x509_certificate(material.server_certificate_path.read_bytes())
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

    assert san.get_values_for_type(x509.DNSName) == [
        "gunther.local", "relay.example.net", "xn--bcher-kva.example.net",
    ]
    assert tuple(san.get_values_for_type(x509.DNSName)) == material.dns_names
    assert san.get_values_for_type(x509.IPAddress) == []
    assert material.ip_addresses == ()

    same = ensure_mobile_gateway_pki(
        storage,
        hostname="gunther.local",
        private_ip_addresses=(),
        extra_dns_names=("xn--bcher-kva.example.net", "relay.example.net"),
    )
    assert same.server_sha256_fingerprint == material.server_sha256_fingerprint


def test_relay_dns_change_reissues_leaf_and_preserves_ca(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    first = ensure_mobile_gateway_pki(
        storage, hostname="gunther.local", private_ip_addresses=(),
        extra_dns_names=("relay.example.net",),
    )
    ca_key = first.ca_private_key_path.read_bytes()
    leaf_key = first.server_private_key_path.read_bytes()

    changed = ensure_mobile_gateway_pki(
        storage, hostname="gunther.local", private_ip_addresses=(),
        extra_dns_names=("phone.example.net",),
    )
    assert changed.dns_names == ("gunther.local", "phone.example.net")
    assert changed.server_sha256_fingerprint != first.server_sha256_fingerprint
    assert changed.ca_sha256_fingerprint == first.ca_sha256_fingerprint
    assert changed.ca_private_key_path.read_bytes() == ca_key
    assert changed.server_private_key_path.read_bytes() == leaf_key


def test_relay_only_leaf_uses_public_name_and_existing_ca(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    lan = ensure_mobile_gateway_pki(
        storage, hostname="gunther.local", private_ip_addresses=["192.168.1.5"]
    )
    material = ensure_mobile_gateway_pki(
        storage, hostname=None, extra_dns_names=("faß.example", "XN--FA-HIA.example.")
    )
    certificate = x509.load_pem_x509_certificate(material.server_certificate_path.read_bytes())
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

    common_names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    assert [item.value for item in common_names] == ["xn--fa-hia.example"]
    assert san.get_values_for_type(x509.DNSName) == ["xn--fa-hia.example"]
    assert san.get_values_for_type(x509.IPAddress) == []
    assert material.ca_sha256_fingerprint == lan.ca_sha256_fingerprint
    assert material.server_sha256_fingerprint != lan.server_sha256_fingerprint


def test_relay_leaf_places_long_dns_names_in_san(tmp_path: Path) -> None:
    hostname = "a" * 63 + ".example"
    material = ensure_mobile_gateway_pki(tmp_path / "pki", extra_dns_names=(hostname,))
    certificate = x509.load_pem_x509_certificate(material.server_certificate_path.read_bytes())
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

    assert san.get_values_for_type(x509.DNSName) == [hostname]
    assert certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME) == []


def test_relay_only_leaf_requires_a_public_name(tmp_path: Path) -> None:
    storage = tmp_path / "pki"
    with pytest.raises(ValueError, match="A public DNS name is required"):
        ensure_mobile_gateway_pki(storage)
    assert not storage.exists()


def test_public_https_origin_uses_nontransitional_idna() -> None:
    assert normalize_public_https_origin("https://faß.example:443/") == "https://xn--fa-hia.example"
    assert normalize_public_https_origin("https://fass.example:8443/") == "https://fass.example:8443"


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("https://ΟΣ-1.example", "https://xn---1-ibcq.example"),
        ("https://relay.ΕΛΛΑΣ", "https://relay.xn--mxahsa5b"),
        ("https://ΟΣ-1.example:8443/", "https://xn---1-ibcq.example:8443"),
    ],
)
def test_public_https_origin_maps_the_original_host_case(raw: str, canonical: str) -> None:
    assert normalize_public_https_origin(raw) == canonical


@pytest.mark.parametrize(
    "hostname", ["*.example.net", "127.0.0.1", "127.1", "::1", "localhost", "phone.localhost"]
)
def test_rejects_invalid_relay_dns_names(tmp_path: Path, hostname: str) -> None:
    storage = tmp_path / "pki"
    with pytest.raises(ValueError, match="valid public DNS name"):
        ensure_mobile_gateway_pki(
            storage, hostname="gunther.local", private_ip_addresses=(), extra_dns_names=(hostname,),
        )
    assert not storage.exists()


def test_leaf_renewal_uses_the_30_day_window() -> None:
    now = datetime.now(UTC)
    assert leaf_needs_renewal(None)
    assert leaf_needs_renewal(now - timedelta(days=1))
    assert leaf_needs_renewal(now + timedelta(days=30))
    assert leaf_needs_renewal((now + timedelta(days=29)).replace(tzinfo=None))
    assert not leaf_needs_renewal(now + timedelta(days=31))


def test_refuses_public_addresses_and_incomplete_ca_state(tmp_path: Path) -> None:
    for directory_name, rejected_address in (
        ("public", "8.8.8.8"),
        ("ipv4-link-local", "169.254.12.8"),
        ("ipv6-link-local", "fe80::20"),
    ):
        with pytest.raises(ValueError, match="private LAN IP"):
            ensure_mobile_gateway_pki(
                tmp_path / directory_name,
                hostname="gunther.local",
                private_ip_addresses=[rejected_address],
            )

    material = ensure_mobile_gateway_pki(
        tmp_path / "incomplete",
        hostname="gunther.local",
        private_ip_addresses=[],
    )
    material.ca_certificate_path.unlink()
    with pytest.raises(MobileGatewayPkiStateError, match="incomplete"):
        ensure_mobile_gateway_pki(
            tmp_path / "incomplete",
            hostname="gunther.local",
            private_ip_addresses=[],
        )
