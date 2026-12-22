"""Create a private certificate authority and an HTTPS certificate for Elvin Ace on your home network.

    .venv\\Scripts\\python.exe scripts\\make_local_cert.py            # data/tls/: ca.crt, server.crt, server.key
    .venv\\Scripts\\python.exe scripts\\make_local_cert.py --renew    # new server certificate, same CA

Why: on plain http the login password, the session cookie and device tokens cross the Wi-Fi in clear text. With
HTTPS on (SSL_CERTFILE / SSL_KEYFILE in .env, then restart) everything is encrypted and cookies get the Secure flag.

Then trust the CA once on every device that opens the app (it never leaves your network):
* Windows: double-click data\\tls\\ca.crt -> Install Certificate -> Current User -> "Trusted Root Certification
  Authorities". Device agents (agent/elvin_agent.py) on other PCs need the same, and use https://<ip>:8777.
* Android: Settings -> Security -> Encryption & credentials -> Install a certificate -> CA certificate.
* iPhone/iPad: AirDrop or e-mail ca.crt, install the profile, then Settings -> General -> About -> Certificate Trust
  Settings -> enable it.
The CA key (ca.key) can sign certificates for any site: it stays in data/tls (owner-only), never copy it anywhere.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import os
import socket
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "tls"


def lan_ips() -> list[str]:
    ips = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # the address used for the default route
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET: nothing is sent
            ips.add(s.getsockname()[0])
        except OSError:
            pass
    return sorted(ip for ip in ips if ipaddress.ip_address(ip).is_private or ipaddress.ip_address(ip).is_loopback)


def _write_private(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    if os.name != "nt":
        path.chmod(0o600)


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def make_ca() -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Elvin Ace local CA ({socket.gethostname()})")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_server(ca_key: ec.EllipticCurvePrivateKey, ca_cert: x509.Certificate,
                hosts: list[str]) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    names: list[x509.GeneralName] = []
    for host in hosts:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            names.append(x509.DNSName(host))
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Elvin Ace")]))
            .issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=825))  # the longest validity browsers accept
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--renew", action="store_true", help="new server certificate signed by the existing CA")
    parser.add_argument("--host", action="append", default=[], help="extra host name or IP (repeatable)")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    ca_key_path, ca_crt_path = OUT / "ca.key", OUT / "ca.crt"
    if args.renew or ca_key_path.exists():
        if not (ca_key_path.exists() and ca_crt_path.exists()):
            sys.exit("No CA in data/tls yet - run without --renew first.")
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        ca_cert = x509.load_pem_x509_certificate(ca_crt_path.read_bytes())
        if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
            sys.exit("data/tls/ca.key is not an EC key made by this script.")
    else:
        ca_key, ca_cert = make_ca()
        _write_private(ca_key_path, _key_pem(ca_key))
        ca_crt_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    hosts = list(dict.fromkeys(["localhost", socket.gethostname().lower(), *lan_ips(), *args.host]))
    key, cert = make_server(ca_key, ca_cert, hosts)
    _write_private(OUT / "server.key", _key_pem(key))
    (OUT / "server.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM)
                                     + ca_cert.public_bytes(serialization.Encoding.PEM))  # full chain
    print(f"HTTPS certificate for: {', '.join(hosts)}")
    print(f"Files in {OUT}: ca.crt (install on your devices), server.crt + server.key (the app).")
    print("Next: set in .env\n  SSL_CERTFILE=data/tls/server.crt\n  SSL_KEYFILE=data/tls/server.key\n"
          "then restart Elvin Ace and open https://<this PC's IP>:8777 (trust ca.crt on each device first).")


if __name__ == "__main__":
    main()
