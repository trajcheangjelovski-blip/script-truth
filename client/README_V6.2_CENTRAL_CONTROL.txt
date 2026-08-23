Truth Scheduler v6.2 - Central Control
======================================

1. Update the coordinator first, then restart the coordinator service.
2. Update each Windows client.
3. Do NOT overwrite/delete local runtime files such as:
   config.json
   schedule.json
   license.lic
   *_history.json
4. In each client's Network tab choose the exact "Coordinator account" for
   that PC and keep administrator overrides enabled.
5. Test/register the PC once.
6. Open the coordinator dashboard. Each registered worker now has a central
   controls panel.

Master pause
------------
Turning "Worker enabled / pause all" off on the server pauses new due worker
activity on the next heartbeat. Cleanup un-retruth operations are still allowed.

Heartbeat
---------
The default heartbeat remains every 2 minutes. The worker now heartbeats even
when Auto Retruth is off.

Remote-control boundary
-----------------------
The server controls operational timing/enable settings only. Truth tokens,
OpenAI API keys, license files and coordinator secrets stay local/private.
