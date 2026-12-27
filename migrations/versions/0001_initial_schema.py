"""Create initial Tomato Live schema.

Revision ID: 0001_initial_schema
Revises:
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    user_role = sa.Enum("CUSTOMER", "RIDER", "RESTAURANT", name="userrole")
    order_status = sa.Enum(
        "PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED",
        name="orderstatus",
    )

    op.create_table(
        "users",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("role", user_role, nullable=False),
        sa.Column("lat", sa.Float()),
        sa.Column("lng", sa.Float()),
        sa.Column("password_hash", sa.String()),
    )
    op.create_table(
        "restaurants",
        sa.Column("id", sa.String(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lng", sa.Float(), nullable=False),
        sa.Column("name", sa.String(), nullable=False, server_default="Tomato Restaurant"),
    )
    op.create_table(
        "riders",
        sa.Column("id", sa.String(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("capacity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("online", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lat", sa.Float()),
        sa.Column("lng", sa.Float()),
        sa.Column("last_seen", sa.DateTime(timezone=True)),
        sa.CheckConstraint("capacity >= 1", name="ck_rider_capacity_positive"),
    )
    op.create_table(
        "orders",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("customer_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("restaurant_id", sa.String(), sa.ForeignKey("restaurants.id"), nullable=False),
        sa.Column("rider_id", sa.String(), sa.ForeignKey("riders.id")),
        sa.Column("status", order_status, nullable=False, server_default="PLACED"),
        sa.Column("total", sa.Float(), nullable=False),
        sa.Column("paid", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("delivery_lat", sa.Float(), nullable=False),
        sa.Column("delivery_lng", sa.Float(), nullable=False),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("delay_reason", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("total >= 0", name="ck_order_total_nonnegative"),
        sa.CheckConstraint(
            "delivery_lat >= -90 AND delivery_lat <= 90",
            name="ck_order_latitude_range",
        ),
        sa.CheckConstraint(
            "delivery_lng >= -180 AND delivery_lng <= 180",
            name="ck_order_longitude_range",
        ),
    )
    op.create_index("ix_orders_customer_id", "orders", ["customer_id"])
    op.create_index("ix_orders_rider_id", "orders", ["rider_id"])

    op.create_table(
        "order_status_history",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("order_id", sa.String(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("from_status", order_status),
        sa.Column("to_status", order_status, nullable=False),
        sa.Column("changed_by", sa.String()),
        sa.Column("reason", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_order_status_history_order_id", "order_status_history", ["order_id"])

    op.create_table(
        "dispatch_offers",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("order_id", sa.String(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("rider_id", sa.String(), sa.ForeignKey("riders.id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("expired", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_dispatch_offers_order_id", "dispatch_offers", ["order_id"])
    op.create_index("ix_dispatch_offers_rider_id", "dispatch_offers", ["rider_id"])
    op.create_index(
        "ix_active_offers_by_rider",
        "dispatch_offers",
        ["rider_id", "accepted", "expired", "expires_at"],
    )
    op.create_index(
        "uq_one_active_offer_per_order",
        "dispatch_offers",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("accepted = false AND expired = false"),
        sqlite_where=sa.text("accepted = false AND expired = false"),
    )

    op.create_table(
        "payment_events",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("request_hash", sa.String(), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=False),
    )
    op.create_table(
        "dispatch_outbox",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("order_id", sa.String(), sa.ForeignKey("orders.id"), nullable=False, unique=True),
        sa.Column("task_id", sa.String()),
        sa.Column("publish_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String()),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("dispatch_outbox")
    op.drop_table("idempotency_keys")
    op.drop_table("payment_events")
    op.drop_table("dispatch_offers")
    op.drop_index("ix_order_status_history_order_id", table_name="order_status_history")
    op.drop_table("order_status_history")
    op.drop_index("ix_orders_rider_id", table_name="orders")
    op.drop_index("ix_orders_customer_id", table_name="orders")
    op.drop_table("orders")
    op.drop_table("riders")
    op.drop_table("restaurants")
    op.drop_table("users")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        order_status = sa.Enum(name="orderstatus")
        user_role = sa.Enum(name="userrole")
        order_status.drop(bind, checkfirst=True)
        user_role.drop(bind, checkfirst=True)
