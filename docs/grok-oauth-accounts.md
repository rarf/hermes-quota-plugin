# Grok OAuth accounts

The quota plugin reads `credential_pool.xai-oauth` and
`providers.xai-oauth.tokens` from the current profile's `auth.json`, then from
the default Hermes root if it differs. Within each store, pool entries are ordered
by saved priority, then the standalone grant is considered. It never scans other
profiles or selects or rotates the runtime credential pool.

Aliases for the same issuer, subject, principal and team count as one account.
These local JWT claims are grouping hints, not identity verification. The alias
with the latest numeric token expiry is used. Without an issuer and subject,
only identical access tokens are deduplicated.

The first account keeps the `grok` cache key. Other accounts use `grok:oauth-<id>`
rows with pseudonymous IDs. Labels use a saved email when available, or `Account
N` otherwise. Labels are visible in the quota cache and UI; tokens, raw claims
and HTTP error bodies are not. Windows and errors stay separate per account.

Every request is a GET to `https://cli-chat-proxy.grok.com/v1/billing?format=credits`,
with redirects disabled. The accounts share a 15-second collection budget.
Missing usage percentages remain unknown even if the server reports a reset.
The plugin does not make inference requests or write auth files. A rejected or
expired token reports `auth-failed`; sign in again through Hermes if necessary.
The opt-in browser collector runs only if there are no saved OAuth credentials.

```bash
hermes quota refresh --provider grok
hermes quota refresh --provider grok --max-age 60
hermes quota status --json --cached
```

The second command skips the billing request if the saved accounts are unchanged
and the Grok reading is less than 60 seconds old. A Grok-only refresh replaces
only the Grok rows, leaving the full cache's refresh time and other providers
untouched. It does nothing when there are no saved OAuth credentials.
