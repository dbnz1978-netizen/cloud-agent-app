from __future__ import annotations

import base64
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> int:
    token = os.environ.get("CLOUD_AGENT_UPDATE_READONLY_TOKEN", "").strip()
    public_b64 = os.environ.get("CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64", "").strip()
    private_pem = os.environ.get("CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM", "")

    missing = [
        name for name, value in (
            ("CLOUD_AGENT_UPDATE_READONLY_TOKEN", token),
            ("CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64", public_b64),
            ("CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM", private_pem),
        ) if not value
    ]
    if missing:
        raise SystemExit("Release signing secrets are not configured: " + ", ".join(missing))
    if "\n" in token or "\r" in token:
        raise SystemExit("The read-only update token must be a single line.")

    try:
        public_bytes = base64.b64decode(public_b64, validate=True)
        if len(public_bytes) != 32:
            raise ValueError("Ed25519 public key must be exactly 32 bytes.")
        private_key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
        if not isinstance(private_key, Ed25519PrivateKey):
            raise ValueError("Signing secret must contain an Ed25519 private key.")
        derived_public = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if derived_public != public_bytes:
            raise ValueError("Public key does not match the private signing key.")
    except Exception as exc:
        raise SystemExit(f"Update signing key configuration is invalid: {type(exc).__name__}") from exc

    target = Path("app/updater/embedded.py")
    target.write_text(
        '"""Generated at release-build time. Do not commit populated values.\\n"""\\n'
        f"UPDATE_ACCESS_TOKEN = {token!r}\\n"
        f"TRUSTED_ED25519_PUBLIC_KEY_B64 = {public_b64!r}\\n",
        encoding="utf-8",
    )
    print("Dedicated read-only token and matching public key injected into release build.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
