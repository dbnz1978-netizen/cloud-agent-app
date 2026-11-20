"""Pinned update source and trust configuration.

The update token is intentionally separate from the writable queue-repository
credential. Leave both values empty until the owner provisions a read-only
fine-grained token and pins the public key produced by the offline key tool.
"""

UPDATE_REPOSITORY = "dbnz1978-netizen/cloud-agent-app"
UPDATE_BRANCH = "main"
UPDATE_MANIFEST_PATH = "updater/update_manifest.json"

# Never reuse config.json's chat-cloud-job token here. That token has write
# permissions to another repository. A value embedded in an EXE is extractable;
# restrict it to Contents: Read on UPDATE_REPOSITORY and rotate it periodically.
UPDATE_ACCESS_TOKEN = ""

# Base64-encoded 32-byte Ed25519 public key. Public key is safe to embed.
# Do not replace with a value fetched from GitHub at run time.
TRUSTED_ED25519_PUBLIC_KEY_B64 = ""

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
UPDATE_CONNECT_TIMEOUT = 10
UPDATE_READ_TIMEOUT = 60
MAX_UPDATE_ASSET_BYTES = 512 * 1024 * 1024
