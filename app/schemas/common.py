from pydantic import BaseModel, ConfigDict, Field, model_validator


class Location(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class StatusUpdate(BaseModel):
    status: str
    reason: str | None = None


class OrderItem(BaseModel):
    name: str | None = None
    price: float = Field(gt=0, allow_inf_nan=False)
    quantity: int = Field(ge=1, le=100)

    model_config = ConfigDict(extra="allow")


class OrderCreate(BaseModel):
    restaurant_id: str
    delivery_lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    delivery_lng: float = Field(ge=-180, le=180, allow_inf_nan=False)
    items: list[OrderItem] = Field(min_length=1)
    total: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def total_matches_items(self):
        expected = sum(item.price * item.quantity for item in self.items)
        if self.total is None:
            self.total = expected
        elif abs(self.total - expected) > 0.01:
            raise ValueError("total must match the item prices and quantities")
        return self
