"""push_excluded_at — exclude ONE channel mapping from automatic stock writes

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-21

Phase 2 Stage 1. Client request of 2026-12-21: 84 Rakuten pairs (商品管理番号 +
SKU管理番号) are to be left out of the scheduled Rakuten stock write — items under
quality control, pages still being prepared, and 「倉庫」 pages that are not on
sale. Some are first set to 0 by hand, some keep RMS's figure untouched. Each is
resumed only when the client names it.

WHY PER MAPPING, AND NOT THE MASTER'S stock_push_paused_at

That hold (0016) stops every write of a master on every channel. In the client's
list, 17 masters have only ONE of their two Rakuten pages excluded — the 「c」
page of R39, R41, R42, B39, B40 and P10, the regular page of N64 silver — and
the client asked for Rakuten only. Holding those masters would also stop the
other page, which is on sale, and their Shopify SKUs. The thing the client
named is one row of channel_sku_mappings, so that is where the flag lives.

WHY NOT is_active = false

`ingest._lookup_mapping` resolves incoming order lines on these rows. A Rakuten
order for an excluded pair still sells our stock and must still deduct it;
deactivating the row turns every such order into a MappingAlert and deducts
nothing. The client asked to stop the WRITING, not the deducting.

WHY A TIMESTAMP AND A REASON, NOT A BOOLEAN

For the reason 0016 gives: an exclusion that outlives what it was taken for is
a silent fault, and "excluded since 12-21, still excluded in March" has to be
answerable. `app.cli.exclude_channel_push --list` reads both.

WHY THIS MIGRATION TOUCHES ZERO ROWS

NULL means 「自動書き込みの対象」 and is the default, so every push behaves
exactly as before until an exclusion is set deliberately by CLI.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_TABLE = "channel_sku_mappings"
_CHECK = "ck_channel_sku_mapping_push_excluded_reason"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("push_excluded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        _TABLE,
        sa.Column("push_excluded_reason", sa.String(length=255), nullable=True),
    )
    # A reason with no exclusion reads as excluded and is not.
    op.create_check_constraint(
        _CHECK,
        _TABLE,
        "push_excluded_reason IS NULL OR push_excluded_at IS NOT NULL",
    )


def downgrade() -> None:
    # Dropping the column silently lifts every exclusion: the next scheduled
    # push writes our figure to pages the client asked to leave alone (some of
    # them quality-control items held at 0). Check
    # `exclude_channel_push --list` first.
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "push_excluded_reason")
    op.drop_column(_TABLE, "push_excluded_at")
