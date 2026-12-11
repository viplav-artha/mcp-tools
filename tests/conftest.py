import os

# `src.server` builds the real server when it is first imported, and by default
# it refuses to build unless authentication is configured (fail closed). The
# other test files only need the server object, so turn auth off for the whole
# test session here, before any of them import it. tests/test_auth.py builds
# its own servers with auth on, and never uses this module-level one.
os.environ["AUTH_REQUIRED"] = "false"

# Same reason for Code Mode: if a developer's .env says CODE_MODE=true, the
# server would show `search`, `get_schema` and `execute` instead of the real
# tools, and every server-level test would see the wrong tool list. Pin it off
# here; tests/test_code_mode.py builds its own servers with it on.
os.environ["CODE_MODE"] = "false"

