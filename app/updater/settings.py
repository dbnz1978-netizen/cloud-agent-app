"""Pinned update source and trust configuration.

Only the public Ed25519 key is embedded in the application. The separate
read-only GitHub token is supplied in the Updates page and stored locally
using Windows DPAPI; it is never mixed with the writable queue credential.
"""

UPDATE_REPOSITORY = "dbnz1978-netizen/cloud-agent-app"
UPDATE_BRANCH = "main"
UPDATE_MANIFEST_PATH = "updater/update_manifest.json"
UPDATER_VERSION = "1.0.0"

from .embedded import TRUSTED_ED25519_PUBLIC_KEY_B64

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
UPDATE_CONNECT_TIMEOUT = 10
UPDATE_READ_TIMEOUT = 60
MAX_UPDATE_ASSET_BYTES = 512 * 1024 * 1024
