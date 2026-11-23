import os

# `src.server` builds the real server when it is first imported, and by default
# it refuses to build unless authentication is configured (fail closed). The
# other test files only need the server object, so turn auth off for the whole
# test session here, before any of them import it. tests/test_auth.py builds
# its own servers with auth on, and never uses this module-level one.
os.environ["AUTH_REQUIRED"] = "false"
