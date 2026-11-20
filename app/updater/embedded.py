"""Build-time pinned public trust key for signed update manifests.

The read-only GitHub token is supplied by the owner in the app's Updates page
and protected locally with Windows DPAPI. Never put a signing private key here.
"""
TRUSTED_ED25519_PUBLIC_KEY_B64 = ""
