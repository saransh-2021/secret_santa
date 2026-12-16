"""Same-origin browser JSON API helpers."""

from http import HTTPStatus

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from backend.constants import API_PREFIX


async def browser_api(request: Request) -> None:
    if request.method == "POST" and (
        request.headers.get("origin") != str(request.base_url).rstrip("/")
        or request.headers.get("x-requested-with") != "XMLHttpRequest"
    ):
        raise HTTPException(HTTPStatus.FORBIDDEN, "Same-origin request required.")


def action_path(request: Request, root: str) -> str:
    return root + request.url.path.removeprefix(root + API_PREFIX)


def completed(destination: str) -> JSONResponse:
    return JSONResponse({"destination": destination})


def failure(status: int, detail: str | None = None, *, renewable: bool = False) -> JSONResponse:
    return JSONResponse(
        {"detail": detail or HTTPStatus(status).phrase, "renewable": renewable}, status_code=status
    )
