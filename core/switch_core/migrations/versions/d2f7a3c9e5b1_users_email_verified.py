"""users.email_verified_at: whether the person proved they own their address

`email_verified_at` is when the person last proved they receive mail at
`users.email`; `email_confirmation_sent_at` is when the confirmation link
still good was mailed; `email_confirmations_sent` is when each link was
mailed since the address was last confirmed or changed, which the limits on
sending them count. A trigger forgets all three when the address changes to a
different one, and the last two when the address is confirmed.

No existing row is backfilled. Nothing stored says an address was proven:
`oidc_identities` records which subject signs in as an account, not whether
the identity provider called the address verified, and a deployment may have
accepted unverified addresses (`GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED=false`),
or created the account from a password sign-up that never checked it. Every
account starts unconfirmed and is confirmed by its next sign-in through an
identity provider that asserts the address verified, by the link mailed to it,
or by an operator (`switch-accounts verify-email`).

Expand only: a process from before this revision neither writes nor reads the
columns, and it never changes an address, so the trigger touches nothing it
writes.

Revision ID: d2f7a3c9e5b1
Revises: d4f8b2a6c913
Create Date: 2026-12-03

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d2f7a3c9e5b1"
down_revision: str | None = "d4f8b2a6c913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

# Copies of the DDL in `db/email_verification_ddl.py`, written out here so
# this migration keeps creating the same objects if that module changes.
CREATE_EMAIL_VERIFIED_FUNCTION = """
CREATE OR REPLACE FUNCTION switch_forget_email_verified() RETURNS trigger AS $$
BEGIN
    IF lower(NEW.email) IS DISTINCT FROM lower(OLD.email) THEN
        IF NEW.email_verified_at IS NOT DISTINCT FROM OLD.email_verified_at THEN
            NEW.email_verified_at := NULL;
        END IF;
        NEW.email_confirmation_sent_at := NULL;
        NEW.email_confirmations_sent := '{}';
    ELSIF NEW.email_verified_at IS NOT NULL AND OLD.email_verified_at IS NULL THEN
        NEW.email_confirmation_sent_at := NULL;
        NEW.email_confirmations_sent := '{}';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

CREATE_EMAIL_VERIFIED_TRIGGER = """
CREATE TRIGGER users_forget_email_verified
    BEFORE UPDATE OF email, email_verified_at ON users
    FOR EACH ROW EXECUTE FUNCTION switch_forget_email_verified()
"""


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_confirmation_sent_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_confirmations_sent",
            postgresql.ARRAY(sa.DateTime(timezone=True)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.execute(CREATE_EMAIL_VERIFIED_FUNCTION)
    op.execute(CREATE_EMAIL_VERIFIED_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS users_forget_email_verified ON users")
    op.execute("DROP FUNCTION IF EXISTS switch_forget_email_verified()")
    op.drop_column("users", "email_confirmations_sent")
    op.drop_column("users", "email_confirmation_sent_at")
    op.drop_column("users", "email_verified_at")
