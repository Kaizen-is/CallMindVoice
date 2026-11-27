"""
HTTPS for the dev site on the office network, so phones and other PCs can use the microphone
(browsers allow it only on https:// or localhost). Run from the repo root:

    backend/.venv/Scripts/python.exe backend/tools/dev_https_cert.py [extra IP or host ...]

Writes, in .certs/ (git-ignored; keep it on this PC):
  dev-ca.key / dev-ca.crt   a certificate authority for this PC only. It is name-constrained to
                            localhost and private addresses (10/8, 172.16/12, 192.168/16, 127/8),
                            so even if its key leaked it could not vouch for any real website.
  dev.key / dev.crt         the site's certificate, signed by it, for localhost, 127.0.0.1, ::1,
                            this PC's LAN addresses and anything given on the command line.
and public/dev-ca.crt (git-ignored): the authority's certificate, for devices to download from
https://<this PC>:3000/dev-ca.crt and install, after which they show no warning.

Run it again when the PC's address changes: the authority is kept (devices that installed it
stay set up), only the site's certificate is renewed. `npm run dev:https` serves the site with it.
"""

import datetime as dt
import ipaddress
import socket
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[2]
CERTS = ROOT / ".certs"
PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"]


def lan_addresses() -> list[str]:
    """This PC's IPv4 addresses on private networks (the one with the default route first)."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent: this only picks the outgoing address
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out = []
    for a in found:
        ip = ipaddress.ip_address(a)
        if ip.is_private and not ip.is_loopback and a not in out:
            out.append(a)
    return out


def write_key(path: Path, key: ec.EllipticCurvePrivateKey) -> None:
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )


def load_or_make_ca() -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key_path, crt_path = CERTS / "dev-ca.key", CERTS / "dev-ca.crt"
    if key_path.exists() and crt_path.exists():
        key = serialization.load_pem_private_key(key_path.read_bytes(), None)
        return key, x509.load_pem_x509_certificate(crt_path.read_bytes())  # type: ignore[return-value]
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"CallMind dev CA ({socket.gethostname()})"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CallMind development (this PC only)"),
        ]
    )
    now = dt.datetime.now(dt.UTC)
    permitted = [x509.DNSName("localhost")] + [x509.IPAddress(ipaddress.ip_network(n)) for n in PRIVATE_NETS]
    permitted.append(x509.IPAddress(ipaddress.ip_network("::1/128")))
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )  # certificate and CRL signing only
        .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    write_key(key_path, key)
    crt_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return key, cert


def make_site_cert(ca_key: ec.EllipticCurvePrivateKey, ca: x509.Certificate, hosts: list[str]) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    names: list[x509.GeneralName] = []
    for h in hosts:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            names.append(x509.DNSName(h))
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CallMind dev site")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=397))  # Apple refuses leaf certificates over 398 days
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    write_key(CERTS / "dev.key", key)
    (CERTS / "dev.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def main() -> None:
    CERTS.mkdir(exist_ok=True)
    extra = sys.argv[1:]
    for h in extra:
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            if h != "localhost":
                sys.exit(f"{h}: the authority only covers localhost and private IP addresses")
            continue
        if not (ip.is_private or ip.is_loopback):
            sys.exit(f"{h}: not a private address; the authority cannot cover it")
    hosts = ["localhost", "127.0.0.1", "::1", *lan_addresses(), *extra]
    hosts = list(dict.fromkeys(hosts))
    ca_key, ca = load_or_make_ca()
    make_site_cert(ca_key, ca, hosts)
    public = ROOT / "public" / "dev-ca.crt"
    public.write_bytes(ca.public_bytes(serialization.Encoding.DER))
    print("site certificate for:", ", ".join(hosts))
    print(f"authority: {CERTS / 'dev-ca.crt'} (devices: https://<address>:3000/dev-ca.crt)")


if __name__ == "__main__":
    main()
