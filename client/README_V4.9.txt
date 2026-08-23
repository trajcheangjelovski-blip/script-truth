Truth Social Scheduler v4.9 - Rank-First Safe Queue

Core rule:
  Priority changes WHICH story gets a slot, never HOW OFTEN the account retruths.

Example with 20-minute global gap:
  22:10 P90
  22:30 P88
  22:50 P85
  23:10 P82
  23:30 P42

If a new P95 arrives and the ranked pool is full:
  P95 enters, all stronger stories shift down by whole 20-minute slots, and the
  true lowest-ranked story drops out.

A P82 is not allowed to disappear merely because it is older than a P42. The
short "Fresh source-post window" controls whether a newly discovered old source
post may enter the queue. Once admitted, rank-first behavior may keep it active
until "Absolute ranked-story age" (24 hours by default). At that absolute age it
becomes EXPIRED.

Statuses:
  pending     = active ranked story
  ranked_out  = removed because stronger stories filled the configured pool
  expired     = reached the absolute ranked-story age
  done        = normal completed non-ranked task / legacy completion
  error       = action failed

Recommended starting settings:
  GLOBAL minimum between Auto Retruths: 20 minutes
  Maximum active ranked stories: 10
  Fresh source-post window: 10 hours
  Absolute ranked-story age: 24 hours
  Max AI evaluations per scan: 10
  Jitter: 0 seconds for Auto Retruth timing

IMPORTANT FOR UPGRADING:
Use the UPDATE zip over your existing scheduler folder. It intentionally does not
contain config.json, schedule.json, histories, or scheduler.log, so your current
accounts and live queue are not overwritten.
