# Security and data handling

1. Keep `HOST=127.0.0.1`; the application refuses non-loopback binding.
2. Do not port-forward this service or expose it to LAN/VPN/public networks.
3. Index only directories explicitly approved by your employer for storage on a personal device.
4. Exclude customer data, production extracts, credentials, private keys, tokens, certificates and secrets.
5. Use sanitized configuration exports and synthetic data for initial testing.
6. This version does not authenticate users; loopback-only is not sufficient for multi-user use.
7. No GCP SDK, Oracle driver, Pub/Sub client, cloud model endpoint or outbound connector is included.
8. No production access, writes, deployments, restarts, SQL execution or message publishing are implemented.
9. Back up the SQLite database securely; it contains copies of indexed source text.
10. Before organization use, obtain security approval and add approved identity, authorization, encryption, audit, retention and endpoint controls.
