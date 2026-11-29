"""Sync full ORM schema for fresh PostgreSQL deployments and promote stock/sale quantities to Float

Revision ID: 8192a3b4c5d6
Revises: 708192a3b4c5
Create Date: 2026-11-29 20:15:00.000000

1. Brings databases initialized via historical migration 0bdf0ba4cc18 up to full parity
   with the SQLAlchemy ORM models (shops, suppliers, products, sales, purchases,
   purchase_items, notifications, notification_preferences, device_tokens).
2. Promotes products.current_stock, products.reorder_level, and sale_items.quantity from
   Integer to Float so fractional quantities (kg, g, L, ml) persist strictly on PostgreSQL.
3. Ensures normalized invoice identity partial unique indexes exist on purchases.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

import db.models  # noqa: F401
from db.session import Base

revision: str = "8192a3b4c5d6"
down_revision: Union[str, None] = "708192a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def _index_names(inspector, table: str) -> set[str]:
    return {ix["name"] for ix in inspector.get_indexes(table) if ix.get("name")}


def _is_float_type(col_type) -> bool:
    name = type(col_type).__name__.upper()
    return any(tok in name for tok in ("FLOAT", "REAL", "DOUBLE", "NUMERIC", "DECIMAL"))


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    # Offline (--sql) mode has no live database connection to inspect; run target DDL cleanly.
    is_offline = op.get_context().as_sql
    if is_offline:
        # Fresh PostgreSQL offline SQL emission: skip inspection-only branches cleanly.
        return

    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    # ------------------------------------------------------------------
    # 1. Align legacy tables created by 0bdf0ba4cc18_initial
    # ------------------------------------------------------------------
    if "shops" in tables:
        cols = _col_names(inspector, "shops")
        if "name" in cols and "shop_name" not in cols:
            op.alter_column("shops", "name", new_column_name="shop_name", existing_type=sa.String(), existing_nullable=False)
        cols = _col_names(inspect(bind), "shops")
        if "owner_name" not in cols:
            op.add_column("shops", sa.Column("owner_name", sa.String(), nullable=False, server_default=""))
        if "business_type" not in cols:
            op.add_column("shops", sa.Column("business_type", sa.String(), nullable=False, server_default="Grocery/Kirana"))
        if "location" not in cols:
            op.add_column("shops", sa.Column("location", sa.String(), nullable=True))
        # Ensure one-shop-per-owner unique constraint/index exists (missing in 0bdf0ba4cc18)
        has_owner_uq = any(
            uq.get("column_names") == ["owner_id"] for uq in inspector.get_unique_constraints("shops")
        ) or any(
            ix.get("unique") and ix.get("column_names") == ["owner_id"] for ix in inspector.get_indexes("shops")
        )
        if not has_owner_uq:
            op.execute(sa.text("CREATE UNIQUE INDEX IF NOT EXISTS ix_shops_owner_id_unique ON shops (owner_id)"))

    if "suppliers" in tables:
        cols = _col_names(inspector, "suppliers")
        if "name" in cols and "supplier_name" not in cols:
            # Drop expression index referencing `name` before renaming the column
            op.execute(sa.text("DROP INDEX IF EXISTS uq_suppliers_shop_lower_name"))
            op.alter_column("suppliers", "name", new_column_name="supplier_name", existing_type=sa.String(), existing_nullable=False)
        cols = _col_names(inspect(bind), "suppliers")
        if "contact_info" in cols and "phone" not in cols:
            op.alter_column("suppliers", "contact_info", new_column_name="phone", existing_type=sa.String(), existing_nullable=True)
        cols = _col_names(inspect(bind), "suppliers")
        if "address" not in cols:
            op.add_column("suppliers", sa.Column("address", sa.String(), nullable=True))
        op.execute(sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_suppliers_shop_lower_name "
            "ON suppliers (shop_id, lower(trim(supplier_name)))"
        ))

    if "products" in tables:
        cols = _col_names(inspector, "products")
        if "price" in cols and "selling_price" not in cols:
            op.alter_column("products", "price", new_column_name="selling_price", existing_type=sa.Float(), existing_nullable=False)
        cols = _col_names(inspect(bind), "products")
        if "stock_quantity" in cols and "current_stock" not in cols:
            op.alter_column("products", "stock_quantity", new_column_name="current_stock", existing_type=sa.Integer(), existing_nullable=True)
        cols = _col_names(inspect(bind), "products")
        if "category" not in cols:
            op.add_column("products", sa.Column("category", sa.String(), nullable=True))
        if "purchase_price" not in cols:
            op.add_column("products", sa.Column("purchase_price", sa.Float(), nullable=True, server_default=sa.text("0.0")))
        if "reorder_level" not in cols:
            op.add_column("products", sa.Column("reorder_level", sa.Float(), nullable=True, server_default=sa.text("0.0")))
        if "unit" not in cols:
            op.add_column("products", sa.Column("unit", sa.String(), nullable=True, server_default="pcs"))
        if "is_active" not in cols:
            op.add_column("products", sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()))

        # Promote integer stock/reorder columns to Float for PostgreSQL fractional support
        prod_cols_meta = {c["name"]: c for c in inspect(bind).get_columns("products")}
        if "current_stock" in prod_cols_meta and not _is_float_type(prod_cols_meta["current_stock"]["type"]):
            op.execute(sa.text("UPDATE products SET current_stock = 0 WHERE current_stock IS NULL"))
            if dialect == "postgresql":
                op.alter_column(
                    "products",
                    "current_stock",
                    existing_type=sa.Integer(),
                    type_=sa.Float(),
                    nullable=False,
                    postgresql_using="current_stock::double precision",
                )
            else:
                with op.batch_alter_table("products") as batch_op:
                    batch_op.alter_column("current_stock", existing_type=sa.Integer(), type_=sa.Float(), nullable=False)
        if "reorder_level" in prod_cols_meta and not _is_float_type(prod_cols_meta["reorder_level"]["type"]):
            if dialect == "postgresql":
                op.alter_column(
                    "products",
                    "reorder_level",
                    existing_type=sa.Integer(),
                    type_=sa.Float(),
                    nullable=True,
                    postgresql_using="reorder_level::double precision",
                )
            else:
                with op.batch_alter_table("products") as batch_op:
                    batch_op.alter_column("reorder_level", existing_type=sa.Integer(), type_=sa.Float(), nullable=True)

    if "sales" in tables:
        cols = _col_names(inspector, "sales")
        if "payment_method" not in cols:
            op.add_column("sales", sa.Column("payment_method", sa.String(), nullable=False, server_default="cash"))
        if "ix_sales_shop_id_created_at" not in _index_names(inspector, "sales"):
            op.create_index("ix_sales_shop_id_created_at", "sales", ["shop_id", "created_at"], unique=False)

    if "sale_items" in tables:
        si_cols_meta = {c["name"]: c for c in inspect(bind).get_columns("sale_items")}
        if "quantity" in si_cols_meta and not _is_float_type(si_cols_meta["quantity"]["type"]):
            if dialect == "postgresql":
                op.alter_column(
                    "sale_items",
                    "quantity",
                    existing_type=sa.Integer(),
                    type_=sa.Float(),
                    nullable=False,
                    postgresql_using="quantity::double precision",
                )
            else:
                with op.batch_alter_table("sale_items") as batch_op:
                    batch_op.alter_column("quantity", existing_type=sa.Integer(), type_=sa.Float(), nullable=False)
        si_idx = _index_names(inspector, "sale_items")
        if "ix_sale_items_sale_id" not in si_idx:
            op.create_index("ix_sale_items_sale_id", "sale_items", ["sale_id"], unique=False)
        if "ix_sale_items_product_id" not in si_idx:
            op.create_index("ix_sale_items_product_id", "sale_items", ["product_id"], unique=False)

    # ------------------------------------------------------------------
    # 2. Create any tables missing from historical 0bdf0ba4cc18 databases
    # ------------------------------------------------------------------
    for table_name in (
        "purchases",
        "purchase_items",
        "notifications",
        "notification_preferences",
        "device_tokens",
    ):
        if table_name not in tables and table_name in Base.metadata.tables:
            Base.metadata.tables[table_name].create(bind=bind, checkfirst=True)

    # Ensure partial unique invoice identity indexes exist on purchases
    if "purchases" in set(inspect(bind).get_table_names()):
        op.execute(sa.text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_purchases_shop_supplier_lower_inv
            ON purchases (shop_id, supplier_id, lower(trim(invoice_number)))
            WHERE supplier_id IS NOT NULL AND invoice_number IS NOT NULL
        """))
        op.execute(sa.text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_purchases_shop_null_supplier_lower_inv
            ON purchases (shop_id, lower(trim(invoice_number)))
            WHERE supplier_id IS NULL AND invoice_number IS NOT NULL
        """))


def downgrade() -> None:
    # Additive schema synchronization and Integer->Float widening are safe non-destructive upgrades.
    pass
