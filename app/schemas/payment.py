from pydantic import BaseModel, Field


class PaymentWebhookData(BaseModel):
    order_id: str = Field(min_length=1)
    amount: float = Field(ge=0, allow_inf_nan=False)


class PaymentWebhookRequest(BaseModel):
    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    data: PaymentWebhookData
