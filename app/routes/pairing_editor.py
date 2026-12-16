"""Private pairing review and explicit three-giver rotation confirmation."""

import logging
from collections.abc import Callable
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.constants import ADMIN_SUBROUTE_PAIRING_EDITOR, PAIRING_SWAP_SIZE
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import ManifestOverwriteError, ManifestStorageError
from app.security.crypto import CryptoDecryptionError
from app.services.matcher import ZeroKnowledgeProofError
from app.services.pairing_swaps import (
    PairingRow,
    SwapError,
    SwapPlan,
    confirm_swap,
    pairing_rows,
    plan_swap,
)
from app.settings import AppSettings

logger = logging.getLogger(__name__)


def build_pairing_editor(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    templates: Jinja2Templates,
    authenticated: Callable[[Request], bool],
    nav_urls: dict[str, str],
    pbkdf2_iterations: int,
) -> APIRouter:
    """Share the existing organizer session checks and admin layout."""
    router = APIRouter()

    @router.get(ADMIN_SUBROUTE_PAIRING_EDITOR)
    @router.post(ADMIN_SUBROUTE_PAIRING_EDITOR)
    async def editor(
        request: Request,
        giver_ids: Annotated[list[str] | None, Form()] = None,
        confirmation: Annotated[str | None, Form()] = None,
    ) -> Response:
        if not settings.pairing_swaps_enabled:
            return Response(status_code=HTTPStatus.NOT_FOUND)
        if not authenticated(request):
            return Response(status_code=HTTPStatus.UNAUTHORIZED)
        rows: tuple[PairingRow, ...] = ()
        plan: SwapPlan | None = None
        status = HTTPStatus.OK
        error = None
        manifest = None
        try:
            manifest = await repository.refresh_if_clean()
            if manifest is None:
                raise SwapError("No active draw.")
            if request.method == "POST":
                plan = await plan_swap(
                    manifest, tuple(giver_ids or ()), settings, pbkdf2_iterations=pbkdf2_iterations
                )
                if confirmation is not None:
                    await confirm_swap(
                        repository,
                        manifest,
                        plan,
                        confirmation,
                        settings,
                        pbkdf2_iterations=pbkdf2_iterations,
                    )
                    return RedirectResponse(
                        nav_urls["pairing_editor_url"] + "?saved=1",
                        status_code=HTTPStatus.SEE_OTHER,
                    )
            else:
                rows = await pairing_rows(manifest, settings, pbkdf2_iterations=pbkdf2_iterations)
        except SwapError as exc:
            status, error = HTTPStatus.BAD_REQUEST, str(exc)
        except ManifestOverwriteError:
            status, error = HTTPStatus.CONFLICT, "The draw or selection changed. Preview again."
        except (ManifestStorageError, CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Unable to verify or save pairing changes")
            status = HTTPStatus.SERVICE_UNAVAILABLE
            error = "Could not verify the draw. Check its current state before trying again."
        return templates.TemplateResponse(
            request=request,
            name="admin_pairing_editor.html",
            status_code=status,
            context={
                **nav_urls,
                "settings": settings.for_draw(manifest),
                "rows": rows,
                "plan": plan,
                "size": PAIRING_SWAP_SIZE,
                "error_message": error,
                "flash_message": "Three assignments updated."
                if rows and request.query_params.get("saved") == "1"
                else None,
            },
        )

    return router
