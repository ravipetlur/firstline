# Resetting your password

Northwind Cloud accounts use an email address and a password. If someone cannot sign in, they
can reset the password themselves from the sign-in page.

## Steps

1. On the sign-in page choose "Forgot password" and enter the account email address.
2. Northwind Cloud sends a reset link to that address. The link is valid for 60 minutes and can
   be used once.
3. Open the link, choose a new password of at least 12 characters, and sign in.

## If the email does not arrive

- Check spam and quarantine folders; the sender is `no-reply@northwind.example`.
- Confirm the address matches the one on the account. Reset emails are only sent to existing
  accounts, and the page shows the same confirmation either way.
- Corporate mail filters sometimes delay links by several minutes. Ask the customer to wait
  10 minutes before requesting another link; each new request invalidates the previous one.
- Accounts that sign in through single sign-on have no Northwind password. Point them to their
  identity provider (see the SSO setup article).

## Locked accounts

After 10 failed sign-in attempts an account is locked for 15 minutes. A password reset does not
unlock it earlier; the lock clears on its own.
