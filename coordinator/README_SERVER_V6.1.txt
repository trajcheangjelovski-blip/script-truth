TRUTH SCHEDULER v6.1 COORDINATOR SERVER
=======================================

This is the server package matched to Truth Scheduler v6.1 clients.

v6.1 changes
------------
- Server/dashboard release label updated to v6.1.
- Explicit dashboard visibility for AI Daily Posts (`ai_daily_post`).
- Dashboard shows AI Daily Posts today and total successful AI Daily Posts.
- Recent activity uses AI Daily Post metadata so the article title is shown even
  when the article is not present in the coordinator `stories` table.
- Existing v6.0 database, API key, account bindings and client licenses remain compatible.
- License format and public key are unchanged.

IMPORTANT FOR HETZNER
---------------------
This coordinator is the central control server. The Windows clients should remain
the executors of Truth Social actions if your working network/IP is required.
Do not put the private license key on this server.

FIRST START
-----------
1. Install Python 3.11+.
2. In this folder run:
     python3 -m venv .venv
     . .venv/bin/activate
     pip install -r requirements.txt
3. Start:
     ./start_coordinator_server.sh
4. On first run `server_config.json` and `coordinator.db` are created.
5. Protect the service using a firewall/private VPN and HTTPS reverse proxy.

UPDATING AN EXISTING v6.0 SERVER
--------------------------------
1. Stop the coordinator.
2. Back up `server_config.json` and `coordinator.db`.
3. Replace `coordinator_server.py`, startup files, requirements and public key
   with this package.
4. KEEP your existing `server_config.json` and `coordinator.db`.
5. Start the coordinator again.

Do NOT upload `license_private_key.pem` to Hetzner.
