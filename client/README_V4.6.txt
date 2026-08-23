Truth Social Scheduler v4.6 - AI Priority Auto Retruth
======================================================

WHAT IT DOES
The Auto Retruth queue is no longer required to remain strictly FIFO. When AI Priority is enabled,
each newly detected story receives an urgency score. Pending Auto Retruth tasks that have not run yet
can then be reordered so stronger/time-sensitive stories receive earlier slots.

EXAMPLE
Existing queue:
  1. Politics          22:40
  2. General           23:00
  3. Soccer            23:20
  4. General           23:40

New major Trump/politics story arrives.
If it scores high but is not breaking, it can take an earlier pending queue slot and push weaker
stories later. If it is genuinely breaking and reaches the configured breaking threshold, it can
jump to ASAP while the remaining queue keeps/reuses the established future slots.

RECOMMENDED SETTINGS
  AI ranking                         ON
  Reshuffle pending queue            ON
  Breaking can jump ASAP             ON
  Model                              gpt-5-nano
  Breaking threshold                 90
  ASAP delay                         1 minute
  Queue window                       12 hours
  Max AI evaluations per scan        20
  Trump priority floor               ON, minimum 82
  Breaking politics floor            ON, minimum 92

OPENAI API KEY
The priority engine reuses the OpenAI API key already saved in the AI tab.
If no key exists or the API request fails, the scheduler automatically uses local priority rules.
Auto Retruth does not stop.

TOKEN TRACKING
AI priority usage is written to ai_priority_usage.json and displayed in the Auto Retruth tab.
The counter includes calls, input tokens, output tokens, total tokens, and last API error.

IMPORTANT QUEUE SAFETY
- Only pending Auto Retruth cycles with count_done == 0 can be reshuffled.
- Once a cycle starts, AI leaves it alone.
- Lower-priority stories are not deleted by reshuffling.
- Existing hard cutoff/end times remain authoritative.
- If moving a task would violate its cutoff, its original time is preserved.

FIRST RUN
Your included config.json has AI Priority enabled because your existing scheduler already had
Auto Retruth configured. Open Auto Retruth, review the AI Priority Engine settings, then use
"Scan source now" to observe the score labels in the Schedule table.

SCHEDULE DISPLAY
AI-controlled Auto Retruth rows show labels such as:
  [P98 BREAKING/TRUMP] [Politics] ...
  [P80] [US News] ...
  [P25] [Sports] ...
