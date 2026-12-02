# Security policy

Firstline reads support tickets, code and logs, and sends redacted text to a model provider.
A security bug here can leak customer data or make the agent act where it shouldn't, so
reports are very welcome.

## Reporting a vulnerability

Please **do not open a public issue.** Report privately through GitHub:
[Report a vulnerability](https://github.com/ravipetlur/firstline/security/advisories/new)
(the Security tab of this repository).

Include what you found, how to reproduce it (a synthetic ticket or config is ideal), and
what an attacker could do with it. This is a small project, so responses are best effort; we
aim to acknowledge reports within 7 days and to agree a disclosure date with you once a fix
is ready.

## Supported versions

Firstline is pre-1.0. Only the latest commit on `main` gets security fixes.

## What matters most

Firstline's safety model makes promises. A way to break any of them is a security bug:

- **Writes.** Anything that writes outside the Writeback module, writes anything other than
  an internal note, or writes while the action is `off` or `shadow`, the kill switch is on, or
  the ticket has changed since the proposal.
- **Redaction.** Ticket, code or log text reaching a model provider, the database, the audit
  log or a report without being redacted, or a placeholder being reversed outside the scrub
  step.
- **The investigate agent.** Reading outside its redacted snapshot, running a tool it wasn't
  given, or reaching the network beyond the model API.
- **Prompt injection.** Text in a ticket, log or code file that makes Firstline take an
  action, change its autonomy, or reveal data it shouldn't.
- **Budget and autonomy.** Bypassing the spend caps, or an action moving up the autonomy
  ladder without an operator flipping it.
- **The admin UI.** Authentication, session or CSRF flaws, or serving on a non-loopback
  address without a token.
- **Secrets.** API tokens or redaction keys ending up in logs, the database, reports or
  error messages.

Out of scope: problems that need a malicious operator (someone who already controls the
config and the host), bugs in the vendors' own services, and denial of service against your
own instance.
