from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate an offline Ed25519 signing key for Cloud Agent updates."
    )
    parser.add_argument("--private-out", type=Path, default=Path("update_signing_private.pem"))
    args = parser.parse_args()

    if args.private_out.exists():
        parser.error(f"Refusing to overwrite existing private key: {args.private_out}")

    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    args.private_out.parent.mkdir(parents=True, exist_ok=True)
    args.private_out.write_bytes(private_pem)
    try:
        os.chmod(args.private_out, 0o600)
    except OSError:
        pass

    print("Private key saved locally. Do NOT upload or commit this file.")
    print("Add the complete PEM file to GitHub Actions secret:")
    print("CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM")
    print()
    print("Public key (safe to store in a build secret):")
    print(base64.b64encode(public_bytes).decode("ascii"))
    print()
    print("Add this exact one-line value to GitHub Actions secret:")
    print("CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
