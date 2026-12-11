import asyncio
import importlib.util
import json
import os
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from fastmcp import FastMCP

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}

DEFAULT_MODEL = "kimi-k2-5"
DEFAULT_BASE_URL = "http://localhost:4000/v1"
DEFAULT_MAX_STEPS = 30
DEFAULT_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_RUNNING = 1
# How long browser_task holds the call open before it gives up waiting (the job
# keeps running). Keep this below the client's own limit: a streamed MCP reply
# is believed to be allowed about 5 minutes (not verified for Open WebUI).
DEFAULT_WAIT_SECONDS = 180.0
DEFAULT_STATUS_WAIT_SECONDS = 25.0
DEFAULT_STATUS_MAX_WAIT_SECONDS = 30.0
# A window left open (keep_open) closes by itself after this long.
DEFAULT_KEEP_OPEN_SECONDS = 600.0
MAX_TASK_LENGTH = 4000
MAX_KEPT_JOBS = 50


# ---------------------------------------------------------------------------
# Settings. Read from the environment at call time, so a change in `.env`
# needs only a server restart and tests can set them freely.
# ---------------------------------------------------------------------------


def _flag(name: str) -> bool:
    # Off unless explicitly turned on. A typo is an error, never a silent choice.
    raw = os.getenv(name, "false").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false")


def _number(name: str, default, kind):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return value


def _llm_key() -> str:
    key = os.getenv("BROWSER_LLM_API_KEY") or os.getenv("LITELLM_VIRTUAL_KEY") or ""
    key = key.strip().strip('"').strip("'")
    if not key:
        raise ValueError("BROWSER_LLM_API_KEY not configured")
    return key


def _allowed_domains() -> list[str]:
    raw = os.getenv("BROWSER_ALLOWED_DOMAINS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Chrome profiles on the machine running this server.
# ---------------------------------------------------------------------------


def _chrome_root() -> Path:
    override = os.getenv("CHROME_USER_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Google" / "Chrome"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(home))) / "Google" / "Chrome" / "User Data"
    return home / ".config" / "google-chrome"


def _list_profiles() -> dict[str, str]:
    """Map each profile's directory name ('Default', 'Profile 1') to its display name."""
    root = _chrome_root()
    try:
        cache = json.loads((root / "Local State").read_text(encoding="utf-8", errors="replace"))[
            "profile"
        ]["info_cache"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    profiles = {}
    for directory, info in cache.items():
        if (root / directory).is_dir():
            name = info.get("name") if isinstance(info, dict) else None
            profiles[directory] = str(name or directory)
    return profiles


def _resolve_profile(requested: str) -> str:
    """Return the profile directory that matches a directory or display name."""
    profiles = _list_profiles()
    if not profiles:
        raise ValueError("No Chrome profiles were found on this machine.")
    exact = [d for d, name in profiles.items() if requested in (d, name)]
    hits = exact or [
        d
        for d, name in profiles.items()
        if requested.casefold() in (d.casefold(), name.casefold())
    ]
    if len(hits) == 1:
        return hits[0]
    listing = ", ".join(f"'{name}' ({d})" for d, name in profiles.items())
    problem = "Several Chrome profiles match" if hits else "No Chrome profile matches"
    raise ValueError(
        f"{problem} '{requested}'. Available profiles: {listing}. "
        "Ask the user which one to use."
    )


def _has_display() -> bool:
    # A visible window needs a screen. macOS and Windows always have one;
    # a Linux server without DISPLAY or WAYLAND_DISPLAY does not.
    if sys.platform.startswith("linux"):
        return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
    return True


# ---------------------------------------------------------------------------
# Jobs. A browsing task takes minutes, longer than most clients wait for one
# tool call, so a task runs in the background and is checked by id.
# ---------------------------------------------------------------------------


@dataclass
class _Job:
    id: str
    task: str
    visible: bool
    chrome_profile: str | None  # profile directory; None means a guest browser
    use_vision: bool
    max_steps: int
    timeout: float
    status: str = "running"  # running | done | failed | cancelled
    result: str | None = None
    error: str | None = None
    steps: int = 0
    handle: "asyncio.Task | None" = None
    # keep_open: leave the visible window open after the task, for the user.
    keep_open: bool = False
    keep_open_seconds: float = 0.0
    browser: object | None = None  # the open window, while one is left open
    close_handle: "asyncio.Task | None" = None  # the timer that closes it


_JOBS: dict[str, _Job] = {}


def _in_use(job: _Job) -> bool:
    # A job occupies a browser while it runs and while its window stays open.
    return job.status == "running" or job.browser is not None


def _running_count() -> int:
    return sum(1 for job in _JOBS.values() if _in_use(job))


def _prune_jobs() -> None:
    # Keep memory bounded: forget the oldest finished jobs, never one in use.
    for job_id in list(_JOBS):
        if len(_JOBS) <= MAX_KEPT_JOBS:
            return
        if not _in_use(_JOBS[job_id]):
            del _JOBS[job_id]


def _short(error: Exception) -> str:
    return f"{type(error).__name__}: {str(error)[:300]}"


def _check_ready() -> None:
    """Fail before starting a job when it could not possibly run."""
    _llm_key()
    if importlib.util.find_spec("browser_use") is None:
        raise ValueError(
            "The browser agent library (browser-use) is not installed on the server. "
            'Install it with: pip install "mcp-tools[browser]"'
        )


async def _run_agent(job: _Job) -> str:
    """Run browser-use for one job and return its final answer."""
    # Imported here so the server starts, and every other tool works, without
    # the heavy browser-use dependency installed.
    from browser_use import Agent, Browser, ChatOpenAI

    llm = ChatOpenAI(
        model=os.getenv("BROWSER_LLM_MODEL", DEFAULT_MODEL),
        base_url=os.getenv("BROWSER_LLM_BASE_URL", DEFAULT_BASE_URL),
        api_key=_llm_key(),
    )
    # keep_alive stops browser-use from closing the window when the agent ends.
    options = {
        "headless": not job.visible,
        "block_ip_addresses": True,
        "keep_alive": job.keep_open,
    }
    domains = _allowed_domains()
    if domains:
        options["allowed_domains"] = domains

    if job.chrome_profile:
        # Runs on a temporary COPY of the profile, so the real one is never
        # locked or changed. Logins in the copy do not carry back.
        browser = Browser("chrome", profile=job.chrome_profile, **options)
    else:
        # A fresh throwaway profile: no logins, cookies or history. This is the
        # guest browser.
        browser = Browser("chromium", **options)
    leave_open = False
    try:
        agent = Agent(task=job.task, llm=llm, browser=browser, use_vision=job.use_vision)
        history = await agent.run(max_steps=job.max_steps)
        job.steps = history.number_of_steps()
        answer = history.final_result() or "The agent finished without giving a final answer."
        if job.keep_open:
            # Only a task that ended normally leaves its window open. A failure,
            # a timeout or a cancel always closes it (the finally below).
            job.browser = browser
            leave_open = True
        return answer
    finally:
        if not leave_open:
            await _stop_quietly(browser)


async def _stop_quietly(browser) -> None:
    try:
        await browser.stop()
    except Exception:
        pass


async def _close_browser(job: _Job) -> None:
    """Close the window a job left open, and cancel its auto-close timer."""
    browser, job.browser = job.browser, None
    timer, job.close_handle = job.close_handle, None
    if timer is not None and timer is not asyncio.current_task():
        timer.cancel()
    if browser is not None:
        await _stop_quietly(browser)


async def _close_later(job: _Job) -> None:
    await asyncio.sleep(job.keep_open_seconds)
    await _close_browser(job)


async def _run_job(job: _Job) -> None:
    try:
        job.result = await asyncio.wait_for(_run_agent(job), timeout=job.timeout)
        job.status = "done"
        if job.browser is not None:
            # The window stays open, but never forever.
            job.close_handle = asyncio.create_task(_close_later(job))
    except asyncio.CancelledError:
        job.status = "cancelled"
        raise
    except asyncio.TimeoutError:
        job.status = "failed"
        job.error = f"The task did not finish within {job.timeout:g} seconds and was stopped."
    except Exception as error:
        job.status = "failed"
        job.error = _short(error)


def _mode_text(job: _Job) -> str:
    window = "visible window" if job.visible else "headless"
    who = f"Chrome profile '{job.chrome_profile}'" if job.chrome_profile else "guest browser"
    return f"{window}, {who}"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


async def chrome_profiles() -> str:
    """List the Chrome profiles on the machine that runs this server.

    Call this only when the user wants the browser agent to use their own
    Chrome profile (their logins) and has not said which one. Show the list
    to the user and ask them to choose. Never pick a profile for them.
    """
    if not _flag("BROWSER_ALLOW_USER_PROFILES"):
        return (
            "Using personal Chrome profiles is turned off on this server. "
            "Browser tasks always run in a guest browser."
        )
    profiles = _list_profiles()
    if not profiles:
        return "No Chrome profiles were found on this machine."
    lines = [f"- {name} (directory: {directory})" for directory, name in profiles.items()]
    return "Chrome profiles:\n" + "\n".join(lines)


async def _start_job(
    task: str,
    visible: bool,
    chrome_profile: str | None,
    use_vision: bool,
    max_steps: int | None,
    keep_open: bool = False,
) -> _Job:
    """Check every rule, then start the job in the background. Raises ValueError."""
    task = (task or "").strip()
    if not task:
        raise ValueError("task must not be empty")
    if len(task) > MAX_TASK_LENGTH:
        raise ValueError(f"task is longer than {MAX_TASK_LENGTH} characters")

    profile_directory = None
    if chrome_profile and chrome_profile.strip():
        if not visible:
            raise ValueError(
                "Headless runs always use a guest browser. "
                "To use a Chrome profile, set visible=true."
            )
        if not _flag("BROWSER_ALLOW_USER_PROFILES"):
            raise ValueError(
                "Using personal Chrome profiles is turned off on this server "
                "(BROWSER_ALLOW_USER_PROFILES). Run it as a guest instead."
            )
        profile_directory = _resolve_profile(chrome_profile.strip())

    if visible and not _has_display():
        raise ValueError("This server has no display, so a visible browser cannot open.")

    keep_open = bool(keep_open)
    if keep_open and not visible:
        raise ValueError(
            "keep_open only works with a visible window. Set visible=true, "
            "or leave keep_open off."
        )
    keep_open_seconds = (
        _number("BROWSER_KEEP_OPEN_SECONDS", DEFAULT_KEEP_OPEN_SECONDS, float) if keep_open else 0.0
    )

    step_cap = _number("BROWSER_MAX_STEPS", DEFAULT_MAX_STEPS, int)
    if max_steps is not None and max_steps < 1:
        raise ValueError("max_steps must be at least 1")
    steps = min(max_steps, step_cap) if max_steps is not None else step_cap

    timeout = _number("BROWSER_TASK_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, float)
    limit = _number("BROWSER_MAX_RUNNING_TASKS", DEFAULT_MAX_RUNNING, int)
    _check_ready()
    if _running_count() >= limit:
        raise ValueError(
            f"{limit} browser task(s) already running. Wait for one to finish, "
            "or cancel it with browser_task_cancel."
        )

    job = _Job(
        id=uuid.uuid4().hex[:12],
        task=task,
        visible=visible,
        chrome_profile=profile_directory,
        use_vision=bool(use_vision),
        max_steps=steps,
        timeout=timeout,
        keep_open=keep_open,
        keep_open_seconds=keep_open_seconds,
    )
    _JOBS[job.id] = job
    _prune_jobs()
    job.handle = asyncio.create_task(_run_job(job))
    return job


async def _wait_for_job(job: _Job, seconds: float, *, cancel_on_abort: bool) -> None:
    """Wait until the job finishes or `seconds` pass, whichever comes first.

    Running out of time does not stop the job. If the caller itself goes away
    (the user pressed stop, the connection dropped) and cancel_on_abort is set,
    the job is cancelled too, so no browser is left running for nobody.
    """
    if job.handle is None or job.status != "running" or seconds <= 0:
        return
    try:
        await asyncio.wait({job.handle}, timeout=seconds)
    except asyncio.CancelledError:
        if cancel_on_abort:
            job.handle.cancel()
        raise


def _result_text(job: _Job) -> str:
    if job.status == "done":
        text = f"Browser task {job.id} finished ({job.steps} steps, {_mode_text(job)}).\n\n{job.result}"
        if job.browser is not None:
            text += (
                f"\n\nThe browser window was left open for the user. It closes by itself "
                f"in {job.keep_open_seconds / 60:g} minutes, or call "
                f"browser_close(job_id='{job.id}') to close it now."
            )
        return text
    if job.status == "cancelled":
        return f"Browser task {job.id} was cancelled."
    return f"Browser task {job.id} failed: {job.error}"


async def browser_task(
    task: str,
    visible: bool = False,
    chrome_profile: str | None = None,
    use_vision: bool = False,
    max_steps: int | None = None,
    keep_open: bool = False,
) -> str:
    """Hand a job to a browser agent and get the finished answer back.

    The agent opens a real browser, follows the instruction (search, read
    pages, click, fill forms) and returns its answer. This call waits until the
    agent is done, usually within a couple of minutes, so call it ONCE and use
    the reply. If the task takes longer than the server's wait limit, the reply
    says it is still running and gives a job id; then call browser_task_status
    once and report honestly if it is still not done. Never call it in a loop.

    Which browser it uses:
    - Default (visible=false): a headless browser that is ALWAYS a guest, with
      no logins, no cookies and nothing saved. Use this unless told otherwise.
    - visible=true: a visible Chrome window on the machine that runs this
      server, so the user can watch. It is still a guest browser unless a
      chrome_profile is given.
    - chrome_profile: set this ONLY when the user explicitly asks to use their
      own browser, their logins or a named Chrome profile. It needs
      visible=true. If they did not say which profile, call chrome_profiles
      and ask the user to choose; never guess. The agent works on a temporary
      copy of the profile.
    - keep_open: by default the window closes when the task ends. Set
      keep_open=true ONLY when the user asks to leave the window open (for
      example "leave it open" or "don't close it"). It needs visible=true. The
      window then closes by itself after a few minutes, or when
      browser_close is called.

    Args:
        task: What to do, in plain language, e.g. "find the price of X on site Y".
        visible: Show the browser window instead of running headless.
        chrome_profile: Name or directory of the user's Chrome profile. Leave
            empty for a guest browser.
        use_vision: Let the agent look at screenshots. Slower and costs more
            tokens; leave off unless the page cannot be understood from text.
        max_steps: Most actions the agent may take. The server caps this.
        keep_open: Leave the visible window open after the task finishes.
    """
    job = await _start_job(task, visible, chrome_profile, use_vision, max_steps, keep_open)
    wait = _number("BROWSER_TASK_WAIT_SECONDS", DEFAULT_WAIT_SECONDS, float)
    await _wait_for_job(job, wait, cancel_on_abort=True)
    if job.status == "running":
        return (
            f"Browser task {job.id} is still running after {wait:g} seconds "
            f"({_mode_text(job)}). Call browser_task_status(job_id='{job.id}') "
            "once to wait longer. Do not poll repeatedly: if it is still running "
            "after that, tell the user it is taking long."
        )
    return _result_text(job)


def _find_job(job_id: str) -> _Job:
    job = _JOBS.get((job_id or "").strip())
    if job is None:
        raise ValueError(f"No browser task with id '{job_id}'.")
    return job


async def browser_task_status(job_id: str, wait_seconds: float | None = None) -> str:
    """Wait for a browser task that browser_task reported as still running.

    Use this only after browser_task said a job is still running. The call
    itself waits (up to about 25 seconds) and returns the finished answer as
    soon as the job is done, so do not call it again right away or in a loop.
    If it is still running after one or two checks, tell the user.

    Args:
        job_id: The id given by browser_task.
        wait_seconds: How long to wait for it to finish. The server caps this.
    """
    job = _find_job(job_id)
    cap = _number("BROWSER_STATUS_MAX_WAIT_SECONDS", DEFAULT_STATUS_MAX_WAIT_SECONDS, float)
    wait = DEFAULT_STATUS_WAIT_SECONDS if wait_seconds is None else wait_seconds
    await _wait_for_job(job, max(0.0, min(wait, cap)), cancel_on_abort=False)
    if job.status == "running":
        return (
            f"Browser task {job.id} is still running ({_mode_text(job)}). "
            "Wait before checking again, or tell the user it is taking long."
        )
    return _result_text(job)


async def browser_task_cancel(job_id: str) -> str:
    """Stop a running browser task and close its browser.

    Args:
        job_id: The id given by browser_task.
    """
    job = _find_job(job_id)
    if job.status != "running":
        if job.browser is not None:
            return f"Task {job.id} has finished but its window is open. Use browser_close to close it."
        return f"Task {job.id} is not running (it is {job.status})."
    if job.handle is not None:
        job.handle.cancel()
        try:
            await job.handle
        except asyncio.CancelledError:
            pass
    job.status = "cancelled"
    return f"Task {job.id} was cancelled."


async def browser_close(job_id: str) -> str:
    """Close a browser window that browser_task left open with keep_open=true.

    Call this when the user says they are done with the open window.

    Args:
        job_id: The id given by browser_task.
    """
    job = _find_job(job_id)
    if job.browser is None:
        return f"Task {job.id} has no open browser window."
    await _close_browser(job)
    return f"Closed the browser window of task {job.id}."


def register(mcp: FastMCP) -> None:
    mcp.tool()(browser_close)
    mcp.tool()(chrome_profiles)
    mcp.tool()(browser_task)
    mcp.tool()(browser_task_status)
    mcp.tool()(browser_task_cancel)
