TRUTH SOCIAL SCHEDULER v3.9 - AUTOMATIC SOURCE RETRUTH + HARD CUTOFF
====================================================================

WHAT IT DOES
------------
Each secondary computer watches your official/source Truth Social account. When a
new matching website post appears, the scheduler reads its Truth status ID and
creates the normal repeating Retruth + Un-retruth cycle automatically.

NEW IN v3.9: ACTIVE-WINDOW / HARD CUTOFF
----------------------------------------
You can set exactly how many hours EACH source post stays in the retruth rotation.
The Auto Retruth tab now shows:

    Stop this post cycle after: [10] hours from source post (hard cutoff)

Example with the default timing:

    Source post published:       10:53
    First retruth:               11:03
    Repeat every:                15 minutes
    Remove/un-retruth after:     10 minutes
    Active cycle:                10 hours
    Hard stop:                   20:53

After 20:53 that source post is DONE and will never be retruthed again by this
automatic task. Newer source posts continue with their own independent 10-hour
windows.

IMPORTANT HARD-CUTOFF RULE
--------------------------
The scheduler will not start a retruth near the end of the active window if that
retruth's paired un-retruth would happen after the cutoff. This prevents an old
post from remaining visibly retruthed after its configured lifetime.

For example, with a 20:53 cutoff and Remove-after = 10 minutes, a planned retruth
at 20:48 is skipped because it could not be removed until 20:58.

SETTINGS
--------
Source official account     Official Truth username/account ID to watch.
Retruth as local account    The secondary account on this PC.
Only posts containing       Usually thetruedefender.news.
Check source every          How often new official posts are discovered.
First retruth after         Delay from original source-post time.
Repeat every                Retruth interval while the post is active.
Remove/un-retruth after     How long each individual retruth remains active.
Random delay up to          Optional timing jitter.
Stop this post cycle after  Total lifetime of that source post in the rotation.

The duration is configurable per computer. Set 10 for ten hours, 6 for six hours,
12 for twelve hours, etc.

UPGRADE NOTE
------------
v3.9 keeps your existing config.json and schedule.json. If you previously saved a
24-hour cycle in v3.8, that value remains 24 until you change it in Auto Retruth.
Fresh configurations default to 10 hours.

NEW IN v4.3 - BULK FIRST-START SPACING
--------------------------------------
When many source posts are discovered in one scan, Auto Retruth no longer gives
them all the same immediate first start. Configure:

    Delay between newly detected posts: [20] minutes

For a first slot of 13:30, a 20-minute bulk gap produces 13:30, 13:50, 14:10,
14:30, and so on. Pending first-start slots from the previous source scan are
also respected. The hard cutoff is never extended just to fit an old post.

LAST SCAN DISPLAY (v4.4)
------------------------
The Auto Retruth tab always shows a separate "Last Auto Retruth scan" timestamp.
It updates after manual and automatic source scans and stays visible independently
from the latest scan-result/status message.
