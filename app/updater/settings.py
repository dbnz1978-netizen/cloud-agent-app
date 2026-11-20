"""Settings for the private-repository update client."""

UPDATE_REPOSITORY = "dbnz1978-netizen/cloud-agent-app"
UPDATE_BRANCH = "main"
UPDATE_MANIFEST_PATH = "updater/update_manifest.json"
UPDATER_VERSION = "1.0.0"

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
UPDATE_CONNECT_TIMEOUT = 10
UPDATE_READ_TIMEOUT = 60
MAX_UPDATE_ASSET_BYTES = 512 * 1024 * 1024
