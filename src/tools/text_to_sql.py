import os

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP

load_dotenv()

DEFAULT_API_URL = "http://localhost:8000"
REQUEST_TIMEOUT_SECONDS = 60.0

# Error fields in the API response, checked in this order. A non-empty one
# means the question could not be answered; its text is meant for the user.
_ERROR_FIELDS = ("company_detection_error", "validation_error", "execution_error")


async def text_to_sql(question: str) -> str:
    """Answer a natural-language financial question by generating and running SQL.

    Converts the question into SQL against real financial data (currently
    Futwork's metrics), executes it, and returns a plain-English answer.
    Always runs fresh against the live database (no caching).

    Args:
        question: The natural-language financial question to answer, e.g.
            "what was Futwork's total revenue in March 2026?".
    """
    api_key = os.getenv("TEXT_TO_SQL_API_KEY")
    if not api_key:
        raise ValueError("TEXT_TO_SQL_API_KEY not configured")
    base_url = os.getenv("TEXT_TO_SQL_API_URL", DEFAULT_API_URL).rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{base_url}/query",
                json={"question": question},
                headers={"X-API-Key": api_key},
            )
    except httpx.TimeoutException:
        raise ValueError("The text-to-SQL service timed out. Try again.") from None
    except httpx.TransportError:
        raise ValueError("The text-to-SQL service is unavailable. Try again later.") from None

    # Messages below never include the URL, the key or the response body.
    if response.status_code in (401, 403):
        raise ValueError("The text-to-SQL service rejected this server's credentials.")
    if response.status_code == 404:
        # The service reports "could not tell which company this is about" as
        # 404 with a user-facing `detail`. A bare "Not Found" means a wrong URL.
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        if isinstance(detail, str) and detail != "Not Found":
            raise ValueError(detail)
    if response.status_code != 200:
        raise ValueError(f"The text-to-SQL service failed (HTTP {response.status_code}).")

    try:
        result = response.json()
    except ValueError:
        raise ValueError("The text-to-SQL service returned an unreadable response.") from None

    if not isinstance(result, dict):
        raise ValueError("The text-to-SQL service returned an unreadable response.")

    for field in _ERROR_FIELDS:
        if result.get(field):
            raise ValueError(result[field])

    if "final_answer" not in result or "generated_sql" not in result:
        raise ValueError("The text-to-SQL service returned an unreadable response.")

    return f"{result['final_answer']}\n\n(SQL used: {result['generated_sql']})"


def register(mcp: FastMCP) -> None:
    mcp.tool()(text_to_sql)
