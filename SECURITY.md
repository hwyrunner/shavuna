# Security Policy

## Reporting a vulnerability

Please report security vulnerabilities through GitHub:

- Preferred: GitHub's private vulnerability reporting — open the
  repository's **Security** tab and choose **Report a
  vulnerability** (GitHub Security Advisories).
- Alternatively, open a GitHub Issue in this repository describing
  the problem in general terms, without exploit details or any
  real phone numbers, credentials, or message content, and ask for
  a private channel to share the details.

Please do not disclose a vulnerability publicly before it has been
reviewed and a fix is available.

## Scope notes

This service accepts webhooks from the internet, so reports about
webhook signature validation, authentication of the voicemail
listen links, SMS-sending abuse (toll fraud), and consent /
opt-out handling are especially relevant. The code's own security
posture — Twilio signature validation on every webhook, hashed
phone numbers in logs, no message bodies in logs — is described in
the README.

## Supported versions

Only the latest state of the default branch is supported with
security fixes.
