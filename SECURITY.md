# Security Policy

## Reporting a Vulnerability

Please do not open public GitHub issues for suspected security vulnerabilities.
Use **GitHub Private Vulnerability Reporting** (Security → Report a vulnerability) on `https://github.com/Skypow2012/tokenloop-pool`, or contact the maintainers via the repository owner profile.

We aim to acknowledge reports within 72 hours.

## Security Model & Token Handling

- **Lender refresh tokens never leave the lender's machine.** The local connector (`token_push_agent.py` / `poolctl.py`) reads local Codex or Kimi Code CLI credentials, refreshes short-lived tokens locally, and only sends the short-lived `access_token` over HTTPS to the TokenLoop pool server. Pairing uses one-time `tl-pair-...` codes, and background pushes use per-key `push_token` credentials.
- **Lender protection caps.** Lenders can set quota-window reserve limits (`lend_max_percent`), concurrency caps, rolling 5-hour token caps, and monthly reference caps. Supply can be disabled or deleted at any time.
- **Local CLI config backups.** `pool_attach` writes isolated profiles or backed-up config sections so `pool_detach` can restore the user's previous configuration.
- **Pool-side secret storage.** Pool API keys are encrypted at rest on the server, and public status endpoints never expose supplier secrets, gateway upstream credentials, or internal infrastructure details.
