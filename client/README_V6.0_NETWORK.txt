TRUTH SOCIAL SCHEDULER v6.0 - LICENSED NETWORK COORDINATOR
==========================================================

WHAT IS NEW
-----------
This version keeps v5.1 Traffic Rotation + v5.2 signed licensing and adds a
central Network Coordinator for multi-PC installations.

The central server remembers:
- Every registered scheduler account/device and its signed license identity.
- The latest Auto Retruth settings observed on each PC.
- Admin overrides for each account.
- Each story discovered by the network, its rank, category, URL and flags.
- Which account is assigned each story and the centrally planned time.
- Every scheduler post, retruth, un-retruth and AI comment that was performed.
- Local pending queue snapshots from the PCs.
- Central account/story cooldowns and cross-account story limits.
- Central AI-comment duplicate checks across accounts.
- A per-account persona/comment-style profile for more distinct comments.

WHY THIS MATTERS
----------------
Five independent PCs can all pick the same high-ranked story. v6.0 makes each
PC ask the server before a story is admitted to the local queue. The server can
allow, delay or reject it based on what the other accounts already did.

DEFAULT CENTRAL POLICY
----------------------
Normal story: max 2 traffic accounts
High-ranked story: max 2 traffic accounts
Breaking/critical story: max 3 traffic accounts
Same account/story memory: 24 hours
Cross-account gap for the same story: 30 minutes
Central per-account action gap: 10 minutes
Topic window: max 3 recent stories from the same category in 90 minutes
AI comment similarity threshold: 82% across recent network comments
Same target post: max 2 accounts with AI comments

All values can be changed from the browser dashboard.

SERVER INSTALL
--------------
1. Copy the separate truth_scheduler_v6_0_coordinator_server folder to the server.
2. Install Python 3 and:
      pip install -r requirements.txt
3. Run Start Coordinator Server.bat (Windows) or start_coordinator_server.sh (Linux).
4. On first start, server_config.json is created automatically and the console
   prints:
      - Dashboard username/password
      - Client API key
5. Restrict TCP/8787 in the firewall to your scheduler PCs/private network.
6. Browse to http://SERVER-IP:8787 and sign in with the dashboard credentials.

CLIENT SETUP - EACH PC
----------------------
1. Keep the valid license. v6.0 will still refuse to run without it.
2. Open the new Network tab.
3. Enable Network Coordinator.
4. Enter http://SERVER-IP:8787 and the Client API key.
5. Set role:
      publisher = The True Defender/source account PC
      traffic   = Henry/Jessica/Harper/Jimm PCs
6. Keep "Apply administrator overrides" enabled.
7. Keep "Fail closed" enabled if you want central stop/control to be mandatory.
8. Click Test / register this PC.

IMPORTANT UPGRADE NOTE
----------------------
Do not copy one PC's config.json, schedule.json, license.lic or history files to
all five PCs. Each PC must keep its own account token, local queue and license.
Use the supplied v6.0 UPDATE package to overwrite only program files.

LICENSES
--------
Licenses remain Ed25519-signed and device-bound. The private signing key stays
only in your separate Admin License Issuer. The coordinator server contains only
the public key and validates the signed client token/device on every API call.

CENTRAL STOP
------------
The dashboard can disable an account. A network-managed recurring retruth is
re-authorized immediately before it fires. With fail-closed enabled, a disabled
account or unreachable coordinator cannot fire that network action.

AI COMMENTS
-----------
Each server account can have a Persona, Comment Style, Preferred Categories and
Avoid Phrases profile. The client includes that profile in AI comment generation.
Before publishing, the generated comment is checked against recent AI comments
from all connected accounts. Similar comments are regenerated up to 3 times.
