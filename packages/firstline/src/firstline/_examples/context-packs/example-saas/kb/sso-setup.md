# Setting up single sign-on (SSO)

Northwind Cloud supports SAML 2.0 single sign-on on the Business and Enterprise plans. Only
workspace owners can configure it.

## Configure the identity provider

1. In Settings, open Security, then Single sign-on, and copy the Assertion Consumer Service URL
   and the Entity ID shown there.
2. Create a SAML application in the identity provider and paste both values.
3. Map the NameID to the user's email address. Optional attributes are `firstName` and
   `lastName`.
4. Download the identity provider metadata (or its certificate and sign-on URL).

## Finish in Northwind Cloud

1. Upload the metadata, or paste the sign-on URL and certificate.
2. Choose "Test connection" and sign in with a test user. Keep your owner session open in
   another browser until the test passes.
3. Turn on "Require SSO" only after the test succeeds.

## Common problems

- "Invalid audience": the Entity ID in the identity provider does not match the one shown in
  Settings.
- "Signature validation failed": the certificate was rotated; upload the new metadata.
- Users locked out after enabling "Require SSO": an owner can sign in with a password using the
  recovery link in Settings to turn the requirement off.
- Email addresses must match exactly (case-insensitive) between the identity provider and the
  Northwind Cloud account.
