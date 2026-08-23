TRUTH SOCIAL SCHEDULER v4.4
===========================

AUTO RETRUTH - LAST SCAN
------------------------
The Auto Retruth tab now always shows a separate line:

    Last Auto Retruth scan: YYYY-MM-DD HH:MM:SS

This timestamp remains visible even after the status line changes to messages such as
"Created 3 retruth cycles" or "Scanned 40 source posts".

It updates after:
- clicking "Scan source now";
- an automatic scan while the desktop application is running; or
- a background scan performed through ts_runner.pyw / Windows Task Scheduler.

The value is stored in config.json under auto_retruth -> last_run, so it remains visible
after restarting the application.

All v4.3 staggered first-start scheduling is unchanged.
