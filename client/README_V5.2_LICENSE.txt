Truth Social Scheduler v5.2 - Licensed Traffic Rotation

This build adds mandatory machine-bound licensing on top of v5.1 Traffic Rotation.

LICENSE BEHAVIOR
- The desktop app will not open beyond the activation screen without a valid license.
- The headless runner exits without doing work when the license is missing, invalid, expired, or for another PC.
- The running desktop app re-checks the license and stops if it becomes invalid.
- Each license is bound to the Windows MachineGuid-derived Device ID shown in the activation window.
- Licenses are signed with Ed25519. The client contains only the public verification key.
- The private signing key exists only in the separate Admin License Issuer package.

ACTIVATION
1. Start Truth Social Scheduler.bat on the client PC.
2. Copy the Device ID shown in the activation window.
3. On the admin PC/server, run license_admin.py from the Admin License Issuer package.
4. Issue a license for that Device ID.
5. Paste the license into the client activation window.
6. After successful activation, license.lic is stored next to the scheduler.

IMPORTANT
Python licensing is a strong access-control layer but is not impossible to bypass if an attacker can edit the source code. For commercial distribution, package the client as a signed executable and keep important coordination/API logic server-side.
