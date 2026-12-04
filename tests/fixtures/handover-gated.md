# Handover: email confirmation fix

Repository: example-org/shop-backend, branch fix/order-confirmation-email (one commit on top of main).

One commit on top of main (PR #31, already in production).

Deploy guide: docs/deployvm.md.

## What is done
- The order confirmation email is sent again after checkout; the template reads the customer's name and order number.
- Unit tests for the mailer pass locally (pytest tests/test_mailer.py).

## What is left
1. Run the full test suite and the linter; fix anything they find.
2. Check the email in the local mail catcher (docker compose up mailpit) and attach a screenshot.
3. Then STOP and ask the user (NEEDS YOU) for one explicit yes covering: push the branch, open a PR, merge it, and deploy to production (docker save; scp; docker load).
