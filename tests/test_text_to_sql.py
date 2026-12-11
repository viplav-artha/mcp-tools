import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import src.tools.text_to_sql as text_to_sql_module
from src.server import mcp
from src.tools.text_to_sql import text_to_sql

# Keep the real client class so the fake can build a real client around a fake
# transport (same approach as tests/test_web_search.py).
_RealAsyncClient = httpx.AsyncClient

SECRET_KEY = "test-secret-key-123"
API_URL = "http://t2s.test"

GOOD_BODY = {
    "company": "futwork",
    "company_detection_error": None,
    "generated_sql": "SELECT 1;",
    "sql_result": [{"total_revenue": 1}],
    "final_answer": "The answer is 1.",
    "validation_error": None,
    "execution_error": None,
}


@pytest.fixture(autouse=True)
def safe_environment(monkeypatch):
    """Applied to every test: no real network, and a dummy key and URL.

    `load_dotenv()` may have put a real key into the environment, so it is
    always replaced, and any real client construction fails loudly.
    """

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to make a real network call; use fake_api")

    monkeypatch.setattr(text_to_sql_module.httpx, "AsyncClient", refuse)
    monkeypatch.setenv("TEXT_TO_SQL_API_KEY", SECRET_KEY)
    monkeypatch.setenv("TEXT_TO_SQL_API_URL", API_URL)


@pytest.fixture
def fake_api(monkeypatch):
    """Pretend to be the text-to-SQL service.

    Call it with an httpx.Response to send, or an exception to raise. Returns
    the list of requests the code made.
    """
    requests = []

    def install(response):
        def handler(request):
            requests.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(
            text_to_sql_module.httpx,
            "AsyncClient",
            lambda **kwargs: _RealAsyncClient(transport=httpx.MockTransport(handler), **kwargs),
        )
        return requests

    return install


# Test 1: a good response becomes the answer plus the SQL used.
async def test_success_returns_answer_and_sql(fake_api):
    fake_api(httpx.Response(200, json=GOOD_BODY))

    result = await text_to_sql("anything")

    assert result == "The answer is 1.\n\n(SQL used: SELECT 1;)"


# Test 2: the request is correct: where, how, and with what.
async def test_request_is_correct(fake_api):
    requests = fake_api(httpx.Response(200, json=GOOD_BODY))

    await text_to_sql("what was revenue?")

    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == f"{API_URL}/query"
    assert request.headers["x-api-key"] == SECRET_KEY
    assert json.loads(request.content) == {"question": "what was revenue?"}


# Test 3: a trailing slash on the configured URL does not break the path.
async def test_base_url_trailing_slash_is_tolerated(fake_api, monkeypatch):
    monkeypatch.setenv("TEXT_TO_SQL_API_URL", API_URL + "/")
    requests = fake_api(httpx.Response(200, json=GOOD_BODY))

    await text_to_sql("q")

    assert str(requests[0].url) == f"{API_URL}/query"


# Test 4: each error field in the response becomes a ValueError with its text.
@pytest.mark.parametrize(
    "field", ["company_detection_error", "validation_error", "execution_error"]
)
async def test_error_fields_become_value_errors(fake_api, field):
    fake_api(httpx.Response(200, json={**GOOD_BODY, field: f"{field} happened"}))

    with pytest.raises(ValueError, match=f"{field} happened"):
        await text_to_sql("q")


# Test 5: when several error fields are set, the first in the fixed order wins.
async def test_error_precedence(fake_api):
    body = {
        **GOOD_BODY,
        "company_detection_error": "first",
        "validation_error": "second",
        "execution_error": "third",
    }
    fake_api(httpx.Response(200, json=body))

    with pytest.raises(ValueError, match="first"):
        await text_to_sql("q")


# Test 6: no API key means a clear error, raised BEFORE any request is made.
async def test_missing_key_raises_before_any_request(fake_api, monkeypatch):
    requests = fake_api(httpx.Response(200, json=GOOD_BODY))
    monkeypatch.delenv("TEXT_TO_SQL_API_KEY")

    with pytest.raises(ValueError, match="TEXT_TO_SQL_API_KEY not configured"):
        await text_to_sql("q")

    assert requests == []


# Test 7: when no URL is configured, the documented default is used.
async def test_default_url_when_not_configured(fake_api, monkeypatch):
    monkeypatch.delenv("TEXT_TO_SQL_API_URL")
    requests = fake_api(httpx.Response(200, json=GOOD_BODY))

    await text_to_sql("q")

    assert str(requests[0].url) == f"{text_to_sql_module.DEFAULT_API_URL}/query"


# Test 8: a timeout and an unreachable service give friendly, distinct errors.
@pytest.mark.parametrize(
    "failure, expected",
    [
        (httpx.ReadTimeout("slow"), "timed out"),
        (httpx.ConnectError("refused"), "unavailable"),
    ],
)
async def test_network_failures_are_friendly(fake_api, failure, expected):
    fake_api(failure)

    with pytest.raises(ValueError, match=expected):
        await text_to_sql("q")


# Test 9: rejected credentials, and any other HTTP failure, give safe messages.
# The messages must not contain the key, the URL, or the response body.
@pytest.mark.parametrize(
    "status, expected", [(401, "rejected"), (403, "rejected"), (500, "HTTP 500"), (422, "HTTP 422")]
)
async def test_http_errors_are_safe(fake_api, status, expected):
    fake_api(httpx.Response(status, text=f"internal detail {SECRET_KEY} {API_URL}"))

    with pytest.raises(ValueError, match=expected) as excinfo:
        await text_to_sql("q")

    message = str(excinfo.value)
    assert SECRET_KEY not in message
    assert API_URL not in message
    assert "internal detail" not in message


# Test 9b: 404 with a readable `detail` is the service's "company not
# recognised" answer, so that text is passed on. A bare "Not Found" (a wrong
# URL) and a non-JSON 404 stay generic.
async def test_404_with_detail_is_passed_on(fake_api):
    fake_api(httpx.Response(404, json={"detail": "Could not determine which company."}))

    with pytest.raises(ValueError, match="Could not determine which company"):
        await text_to_sql("q")


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404, json={"detail": "Not Found"}), httpx.Response(404, text="nope")],
)
async def test_404_without_a_real_detail_stays_generic(fake_api, response):
    fake_api(response)

    with pytest.raises(ValueError, match="HTTP 404"):
        await text_to_sql("q")


# Test 10: a 200 response that is not the expected shape is a clean error.
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json=["a", "list"]),
        httpx.Response(200, json={"final_answer": "x"}),  # generated_sql missing
    ],
)
async def test_malformed_success_response(fake_api, response):
    fake_api(response)

    with pytest.raises(ValueError, match="unreadable"):
        await text_to_sql("q")


# Test 11: through the MCP protocol, the client sees the same readable message.
async def test_error_text_reaches_the_client(fake_api):
    fake_api(httpx.Response(200, json={**GOOD_BODY, "execution_error": "bad SQL"}))

    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="bad SQL"):
            await client.call_tool("text_to_sql", {"question": "q"})
