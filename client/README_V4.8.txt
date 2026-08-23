Truth Social Scheduler v4.8 - How the ranked queue works
=========================================================

Recommended settings for the included configuration:

  GLOBAL minimum between Auto Retruths: 20 minutes
  Maximum active ranked stories:         10
  Repeat every (same story eligibility): 35 minutes
  Remove/un-retruth after:               15 minutes
  AI priority:                           ON
  AI reshuffle:                          ON

IMPORTANT
---------
The 20-minute value is now the master anti-spam rule.

Example current queue:
  12:00  Politics       P78
  12:20  Soccer         P30
  12:40  General        P55
  13:00  Politics       P70

A new breaking Trump/critical story is P97. It receives the next legal ranked
slot and lower-ranked stories move down on the same 20-minute grid. The
scheduler does NOT create 12:01, 12:02, 12:03 bursts.

When the pool already contains 10 active stories:
- New P92 vs current lowest P28 -> P92 enters; P28 future cycle stops.
- New P20 vs current lowest P28 -> P20 is rejected; the existing queue stays.

"Repeat every 35 minutes" no longer means 10 independent stories are each
allowed to fire every 35 minutes regardless of one another. It means the same
story is not eligible again before 35 minutes; the global queue may push it
later. This is required to keep the whole account at least 20 minutes apart.

Breaking / terror / disaster behavior
--------------------------------------
Critical and breaking stories can take the first legally available slot. They
never break the global minimum gap after the previous Auto Retruth. Priority
changes the ORDER, not the posting frequency.

Single-instance behavior
------------------------
Do not try to run multiple copies from the same folder. v4.8 now blocks this
itself. If the GUI is open, the Windows Task Scheduler runner will simply exit;
the GUI is already processing the schedule.
