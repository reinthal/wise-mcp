import json
import os
from decimal import Decimal
from typing import Any

import httpx
from fastmcp.exceptions import ToolError
from pydantic import TypeAdapter, ValidationError

API_BASE = os.environ.get("WISE_API_BASE", "https://api.wise.com").rstrip("/")
API_KEY = os.environ.get("WISE_API_KEY")

TELL_THE_USER = "Retrying will not help; tell the user."
NEEDS_STRONG_AUTHENTICATION = (
    "Wise only releases that after strong customer authentication, which this server "
    f"cannot perform. {TELL_THE_USER}"
)
WISE_FAILED = "Wise failed on its side. Retry later."
STATUS_MEANINGS = {
    400: "Wise rejected the request as invalid.",
    401: f"Wise rejected this server's API token (WISE_API_KEY). {TELL_THE_USER}",
    403: "This server's Wise API token is not allowed to read that.",
    404: "Wise has no such record.",
    429: "Wise is rate limiting this server. Wait a minute, then retry.",
}


class WiseError(ToolError):
    """A failure put in words the calling model can act on."""


async def fetch[Shape](
    path: str,
    shape: type[Shape],
    what: str,
    *,
    meanings: dict[int, str] | None = None,
    **query: Any,
) -> Shape:
    response = await _get(path, what, query)
    if response.is_error:
        raise WiseError(_refusal(response, what, meanings or {}))
    return _parsed(response, shape, what)


async def _get(path: str, what: str, query: dict[str, Any]) -> httpx.Response:
    if not API_KEY:
        raise WiseError(
            f"This server has no Wise API token (WISE_API_KEY is not set), so it cannot "
            f"fetch {what}. {TELL_THE_USER}"
        )
    try:
        async with httpx.AsyncClient(base_url=API_BASE, timeout=30) as client:
            return await client.get(
                path,
                params={name: value for name, value in query.items() if value is not None},
                headers={"Authorization": f"Bearer {API_KEY}", "Accept-Language": "en"},
            )
    except httpx.HTTPError as error:
        raise WiseError(
            f"Could not reach Wise to fetch {what} ({error!r}). Nothing was returned; "
            "retry in a moment."
        ) from error


def _refusal(response: httpx.Response, what: str, meanings: dict[int, str]) -> str:
    status = response.status_code
    if response.headers.get("x-2fa-approval-result") == "REJECTED":
        meaning = NEEDS_STRONG_AUTHENTICATION
    else:
        meaning = (STATUS_MEANINGS | meanings).get(status, WISE_FAILED if status >= 500 else "")
    said = response.text.strip()[:300] or "nothing more"
    return " ".join(
        filter(None, [f"Wise answered HTTP {status} when asked for {what}.", meaning, f"Wise said: {said}"])
    )


def _parsed[Shape](response: httpx.Response, shape: type[Shape], what: str) -> Shape:
    try:
        return TypeAdapter(shape).validate_python(json.loads(response.text, parse_float=Decimal))
    except ValidationError as error:
        raise WiseError(
            f"Wise's answer for {what} is not shaped the way this server relies on "
            f"({_problems(error)}). Nothing is returned rather than something guessed. "
            f"{TELL_THE_USER}"
        ) from error
    except ValueError as error:
        raise WiseError(
            f"Wise answered HTTP {response.status_code} for {what} with something that is "
            f"not JSON: {response.text[:200]!r}. Retry later."
        ) from error


def _problems(error: ValidationError, shown: int = 5) -> str:
    problems = [
        f"{'.'.join(map(str, problem['loc'])) or 'the answer'}: {problem['msg']}"
        for problem in error.errors()
    ]
    hidden = len(problems) - shown
    return "; ".join(problems[:shown] + ([f"and {hidden} more"] if hidden > 0 else []))
