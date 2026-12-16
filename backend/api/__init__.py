"""Same-origin browser endpoints sharing form validation and application state with HTML."""

from http import HTTPStatus

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.responses import Response

from backend.constants import API_PREFIX


def api_request(request: Request) -> bool:
    return bool(getattr(request.state, "browser_api", False))


async def browser_api(request: Request) -> None:
    request.state.browser_api = True
    if request.method == "POST" and (
        request.headers.get("origin") != str(request.base_url).rstrip("/")
        or request.headers.get("x-requested-with") != "XMLHttpRequest"
    ):
        raise HTTPException(HTTPStatus.FORBIDDEN, "Same-origin request required.")


def action_path(request: Request, root: str) -> str:
    if api_request(request):
        return root + request.url.path.removeprefix(root + API_PREFIX)
    return request.url.path


def completed(request: Request, destination: str) -> Response:
    if api_request(request):
        return JSONResponse({"destination": destination})
    return RedirectResponse(destination, status_code=HTTPStatus.SEE_OTHER)


def failure(status: int, detail: str | None = None, *, renewable: bool = False) -> Response:
    return JSONResponse(
        {"detail": detail or HTTPStatus(status).phrase, "renewable": renewable}, status_code=status
    )
