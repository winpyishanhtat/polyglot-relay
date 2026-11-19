"""Create the private CA and the certificate the relay's processes use for mutual TLS.

    python tools/make_certs.py              # writes certs/ca.pem, certs/node.pem, certs/node-key.pem

Then start the stack with compose.tls.yaml added (it mounts certs/ and sets POLYGLOT_TLS_*). The CA key is
written too (certs/ca-key.pem) so more certificates can be issued later; keep certs/ out of git (it is in
.gitignore) and off shared drives. One certificate serves every process: they are all members of the same cluster.
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


DEFAULT_NAMES = ["polyglot-relay", "localhost", "broker-1", "broker-2", "broker-3", "ui"]


def _key():
    return ec.generate_private_key(ec.SECP256R1())


def _pem_key(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def make(out: pathlib.Path, days: int = 825, names: list[str] | None = None) -> dict[str, pathlib.Path]:
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = _key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Polyglot Relay cluster CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
          .not_valid_after(now + dt.timedelta(days=days))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                       key_encipherment=False, data_encipherment=False, key_agreement=False,
                                       encipher_only=False, decipher_only=False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    node_key = _key()
    names = names or DEFAULT_NAMES
    node = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "polyglot-relay")]))
            .issuer_name(ca_name).public_key(node_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    files = {"ca": out / "ca.pem", "ca_key": out / "ca-key.pem", "cert": out / "node.pem", "key": out / "node-key.pem"}
    files["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    files["ca_key"].write_bytes(_pem_key(ca_key))
    files["cert"].write_bytes(node.public_bytes(serialization.Encoding.PEM))
    files["key"].write_bytes(_pem_key(node_key))
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="certs")
    parser.add_argument("--days", type=int, default=825)
    parser.add_argument("--name", action="append", default=[],
                        help="another host name the certificate is valid for (repeatable), e.g. a server's DNS name")
    args = parser.parse_args(argv)
    files = make(pathlib.Path(args.out), args.days, (DEFAULT_NAMES + args.name) if args.name else None)
    print("Wrote " + ", ".join(str(p) for p in files.values()))
    print("Start the stack with -f compose.tls.yaml added to turn on mutual TLS.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
