Truth Scheduler v5.0 - Stable Ranked Slots
==========================================

This is a stability update for the v4.9 ranked Auto Retruth queue.

Expected behavior with a 20-minute global gap:

20:03:53  P95
20:23:53  P85
20:43:53  P82
21:03:53  P82
...

Normal background checks DO NOT change those times.

If a new P99 story is admitted and deserves the first slot, the scheduler may
reorder the queue once. Lower-ranked stories move down by whole 20-minute slots.
If the ranked queue is full, the lowest-ranked story is removed/rejected.

A breaking story's ASAP rule is applied once when that new story is admitted.
It is not re-applied every scheduler tick.

If the scheduler checks a few seconds after a scheduled time, the overdue
highest-ranked story is allowed to run in that pass. The following Auto Retruth
slot is then at least the configured global gap after the real execution time.
