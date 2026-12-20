"""Authenticated queue interface for external email consumers."""

from __future__ import annotations

import base64
import hmac
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from itsdangerous import BadData, URLSafeSerializer
from pydantic import BaseModel, Field

from backend.constants import (
    EMAIL_CONSUMER_AUTH_HEADER,
    EMAIL_CONSUMER_RECEIPT_SALT,
    PBKDF2_ITERATIONS,
    ROUTE_EMAIL_CONSUMER_CLAIM,
    ROUTE_EMAIL_CONSUMER_FINISH,
    EmailCampaignKind,
    RecoveryKind,
)
from backend.database import DatabasePlugin, EmailRequest, QueueUnavailableError
from backend.services.email_worker import EmailQueueWorker, PreparedWorkerClaim
from backend.settings import AppSettings


class ConsumerAttachment(BaseModel):
    """One base64 attachment exposed only to the authenticated transport consumer."""

    filename: str
    content_type: str
    data_base64: str


class ConsumerMessage(BaseModel):
    """One freshly rendered outbound message exposed only to the consumer."""

    to: str
    subject: str
    plain_body: str
    html_body: str
    attachments: list[ConsumerAttachment] = Field(default_factory=list)


class ConsumerClaim(BaseModel):
    """One claimed message and the signed receipt used to settle it."""

    claim: str
    message: ConsumerMessage
    settlement_receipt: str


class ConsumerClaimBatch(BaseModel):
    """Bounded set of queue rows leased to an external consumer."""

    jobs: list[ConsumerClaim]


class ConsumerFinish(BaseModel):
    """Transport acknowledgement used to settle one signed claim receipt."""

    settlement_receipt: str = Field(min_length=1, max_length=8192)
    sent: bool


class ConsumerFinishResult(BaseModel):
    """Final state recorded for one external-consumer claim."""

    state: str


class SettlementPayload(BaseModel):
    """Validated signed claim data required for safe external settlement."""

    claim: str = Field(min_length=1, max_length=256)
    scope: str = Field(min_length=1, max_length=256)
    giver_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=64)
    draw_id: str | None = Field(default=None, max_length=256)
    arrival_date_label: str = Field(default="", max_length=256)
    include_revealed: bool = False
    recovery_token: str = Field(default="", max_length=1024)
    pin_recovery_until: int = Field(default=0, ge=0)


def _authenticate_consumer(settings: AppSettings, provided_secret: str | None) -> str:
    """Validate the shared consumer secret without exposing either secret value."""
    expected = settings.google_script_secret.get_secret_value().strip()
    if not expected:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "Email consumer is not configured.")
    if not provided_secret or not hmac.compare_digest(provided_secret, expected):
        raise HTTPException(HTTPStatus.UNAUTHORIZED, "Invalid email consumer credential.")
    return expected


def _serializer(secret: str) -> URLSafeSerializer:
    """Build the receipt signer used by claim and finish requests."""
    return URLSafeSerializer(secret, salt=EMAIL_CONSUMER_RECEIPT_SALT)


def _settlement_payload(item: PreparedWorkerClaim) -> dict[str, Any]:
    """Build the signed-only claim fields needed after transport acknowledgement."""
    return {
        "claim": item.claim,
        "scope": item.job.scope,
        "giver_id": item.job.giver_id,
        "kind": item.job.kind.value,
        "draw_id": item.job.draw_id,
        "arrival_date_label": item.job.arrival_date_label,
        "include_revealed": item.job.include_revealed,
        "recovery_token": item.prepared.recovery_token,
        "pin_recovery_until": item.prepared.pin_recovery_until,
    }


def _email_request(payload: SettlementPayload) -> EmailRequest:
    """Rebuild one typed queue job from a verified settlement receipt."""
    kind: RecoveryKind | EmailCampaignKind
    try:
        kind = RecoveryKind(payload.kind)
    except ValueError:
        try:
            kind = EmailCampaignKind(payload.kind)
        except ValueError as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, "Invalid email job kind.") from exc
    return EmailRequest(
        scope=payload.scope,
        giver_id=payload.giver_id,
        kind=kind,
        draw_id=payload.draw_id,
        arrival_date_label=payload.arrival_date_label,
        include_revealed=payload.include_revealed,
    )


def build_email_consumer_router(
    *,
    settings: AppSettings,
    database: DatabasePlugin,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> APIRouter:
    """Mount authenticated queue claim and settlement routes for Apps Script."""
    router = APIRouter()
    worker = EmailQueueWorker(
        settings,
        database=database,
        pbkdf2_iterations=pbkdf2_iterations,
    )

    @router.post(ROUTE_EMAIL_CONSUMER_CLAIM, response_model=ConsumerClaimBatch)
    async def claim_email_batch(
        consumer_secret: str | None = Header(default=None, alias=EMAIL_CONSUMER_AUTH_HEADER),
    ) -> ConsumerClaimBatch:
        """Lease and freshly render one bounded batch for the authenticated consumer."""
        signer = _serializer(_authenticate_consumer(settings, consumer_secret))
        try:
            claimed = await worker.claim_prepared_batch()
        except QueueUnavailableError as exc:
            raise HTTPException(
                HTTPStatus.SERVICE_UNAVAILABLE, "Email queue is unavailable."
            ) from exc
        return ConsumerClaimBatch(
            jobs=[
                ConsumerClaim(
                    claim=item.claim,
                    message=ConsumerMessage(
                        to=item.prepared.message.to,
                        subject=item.prepared.message.subject,
                        plain_body=item.prepared.message.plain_body,
                        html_body=item.prepared.message.html_body,
                        attachments=[
                            ConsumerAttachment(
                                filename=attachment.filename,
                                content_type=attachment.content_type,
                                data_base64=base64.b64encode(attachment.data).decode("ascii"),
                            )
                            for attachment in item.prepared.message.attachments
                        ],
                    ),
                    settlement_receipt=signer.dumps(_settlement_payload(item)),
                )
                for item in claimed
            ]
        )

    @router.post(ROUTE_EMAIL_CONSUMER_FINISH, response_model=ConsumerFinishResult)
    async def finish_email_claim(
        outcome: ConsumerFinish,
        consumer_secret: str | None = Header(default=None, alias=EMAIL_CONSUMER_AUTH_HEADER),
    ) -> ConsumerFinishResult:
        """Verify one signed receipt and apply the consumer's acknowledged outcome."""
        signer = _serializer(_authenticate_consumer(settings, consumer_secret))
        try:
            payload = SettlementPayload.model_validate(signer.loads(outcome.settlement_receipt))
        except (BadData, ValueError) as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, "Invalid settlement receipt.") from exc
        try:
            state = await worker.settle_prepared_claim(
                payload.claim,
                _email_request(payload),
                sent=outcome.sent,
                token=payload.recovery_token,
                pin_until=payload.pin_recovery_until,
            )
        except QueueUnavailableError as exc:
            raise HTTPException(HTTPStatus.CONFLICT, "Email claim is no longer available.") from exc
        return ConsumerFinishResult(state=state.value)

    return router
