import importlib.util
import os

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}

DEFAULT_MAX_TOOL_CALLS = 20
DEFAULT_TIMEOUT_SECONDS = 60.0


class CodeModeConfigError(RuntimeError):
    """The CODE_MODE environment variables are invalid or cannot be honoured.

    Raised at startup so a misconfigured server never runs half-configured.
    """


def _code_mode_enabled() -> bool:
    # Off unless explicitly turned on. A typo is an error, never a silent
    # choice, because turning this on changes what every client sees.
    raw = os.getenv("CODE_MODE", "false").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise CodeModeConfigError("CODE_MODE must be true or false")


def _positive_number(name: str, default, kind):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise CodeModeConfigError(f"{name} must be a number") from None
    if value <= 0:
        raise CodeModeConfigError(f"{name} must be greater than zero")
    return value


def build_code_mode(sandbox_provider=None):
    """Return the CodeMode transform to attach to the server, or None when off.

    With CODE_MODE on, clients no longer see the individual tools. They see
    `search`, `get_schema` and `execute`, and call the real tools by writing a
    short Python program inside `execute`. The real tools stay registered, and
    their per-tool permissions still apply to every call made from that code.

    `sandbox_provider` is for tests: passing one skips the check for the real
    sandbox library.
    """
    if not _code_mode_enabled():
        return None

    max_tool_calls = _positive_number("CODE_MODE_MAX_TOOL_CALLS", DEFAULT_MAX_TOOL_CALLS, int)
    timeout = _positive_number("CODE_MODE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, float)

    if sandbox_provider is None and importlib.util.find_spec("pydantic_monty") is None:
        raise CodeModeConfigError(
            "CODE_MODE is on but the sandbox library (pydantic-monty) is not installed. "
            'Install it with: pip install "fastmcp[code-mode]"'
        )

    # Imported here, not at the top: fastmcp.experimental can change between
    # versions, and the server must keep working with CODE_MODE off.
    from fastmcp.experimental.transforms.code_mode import CodeMode

    return CodeMode(
        sandbox_provider=sandbox_provider,
        max_tool_calls=max_tool_calls,
        wall_clock_timeout_secs=timeout,
    )
