# Security

Please report security problems privately through GitHub's "Report a vulnerability" (Security
tab of this repository), not in a public issue.

The hub is meant for a home LAN. Its web page, TV socket and preview controls have no login; they
refuse browser pages from other origins, and the assistant API needs a bearer token. Do not
expose port 8787 to the internet. Tokens (`config/ma_token`, `config/ha_token`,
`config/mqtt_login`, `config/api_token`) are read from files, never logged, and never sent to a
TV or a browser.
