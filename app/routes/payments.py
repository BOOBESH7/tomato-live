from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session
from ..database import get_db
from ..schemas.payment import PaymentWebhookRequest
from ..services.payment import process_payment, verify_signature

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.post("/webhook")
async def payment_webhook(
    body: PaymentWebhookRequest,
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()
    if x_signature is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing signature")
    verify_signature(raw_body, x_signature)
    try:
        processed = process_payment(
            db,
            body.id,
            body.type,
            body.data.order_id,
            body.data.amount,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"processed": processed}
