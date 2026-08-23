Truth Scheduler v6.2 Central Control Coordinator
================================================

Upgrade from v6.1
-----------------
1. Keep these existing runtime files:
   server_config.json
   coordinator.db
2. Pull/copy the new coordinator_server.py and documentation.
3. Restart the systemd service:
   sudo systemctl restart truth-coordinator
4. Verify:
   curl -s http://127.0.0.1:8787/api/v1/health
   Expected version: 6.2

Database migration
------------------
The server automatically adds module-control columns to the existing accounts
schema. Existing accounts, assignments, actions, device bindings and history are
preserved.

Dashboard
---------
Each registered account/worker can now be centrally controlled for:
- worker enabled / pause state
- role
- Auto Retruth operational settings
- AI Daily Posts scheduling/settings
- RSS AutoPost operational settings
- account persona/comment profile fields already present in v6.1

Security
--------
- Keep coordinator.db and server_config.json private.
- Keep port 8787 bound to localhost/private networking and expose the dashboard
  only through your HTTPS reverse proxy.
- The coordinator no longer prints dashboard/client secrets to service logs.
- Private license signing keys never belong on this server.
