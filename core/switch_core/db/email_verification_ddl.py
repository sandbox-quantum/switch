"""The trigger that forgets an account's confirmed address when the address
changes, and its count of confirmation links when it is confirmed.

`users.email_verified_at` says the person proved they receive mail at
`users.email`; joining a workspace by domain, accepting an addressed
invitation and having a sign-in linked by address all rest on it. That proof
is about one address, so a change to another one (any change but case, which
names the same mailbox here, `ix_users_email_lower`) must take it away, and a
confirmation link mailed to the old address must stop working. A trigger is
the one place no path that changes the address can skip. An update that sets a
new `email_verified_at` along with the new address keeps it: whoever made it
proved the new one.

The same trigger empties `users.email_confirmations_sent`, which the limits on
mailing confirmation links count (`gateway/email_verification.py`), when the
address changes and when it is confirmed, however it is confirmed: by its
link, an identity provider's sign-in, WorkOS, or an operator.

The migration that installs this carries its own copy, frozen as it was
written; this copy is what `create_all` builds for the tests.
"""

from __future__ import annotations

EMAIL_VERIFIED_FUNCTION_NAME = "switch_forget_email_verified"
EMAIL_VERIFIED_TRIGGER_NAME = "users_forget_email_verified"

CREATE_EMAIL_VERIFIED_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {EMAIL_VERIFIED_FUNCTION_NAME}() RETURNS trigger AS $$
BEGIN
    IF lower(NEW.email) IS DISTINCT FROM lower(OLD.email) THEN
        IF NEW.email_verified_at IS NOT DISTINCT FROM OLD.email_verified_at THEN
            NEW.email_verified_at := NULL;
        END IF;
        NEW.email_confirmation_sent_at := NULL;
        NEW.email_confirmations_sent := '{{}}';
    ELSIF NEW.email_verified_at IS NOT NULL AND OLD.email_verified_at IS NULL THEN
        NEW.email_confirmation_sent_at := NULL;
        NEW.email_confirmations_sent := '{{}}';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

CREATE_EMAIL_VERIFIED_TRIGGER = f"""
CREATE TRIGGER {EMAIL_VERIFIED_TRIGGER_NAME}
    BEFORE UPDATE OF email, email_verified_at ON users
    FOR EACH ROW EXECUTE FUNCTION {EMAIL_VERIFIED_FUNCTION_NAME}()
"""

DROP_EMAIL_VERIFIED_TRIGGER = (
    f"DROP TRIGGER IF EXISTS {EMAIL_VERIFIED_TRIGGER_NAME} ON users"
)
DROP_EMAIL_VERIFIED_FUNCTION = (
    f"DROP FUNCTION IF EXISTS {EMAIL_VERIFIED_FUNCTION_NAME}()"
)
