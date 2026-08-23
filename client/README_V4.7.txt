Truth Social Scheduler v4.7 - Critical Breaking AI Auto Retruth
===============================================================

WHAT IS NEW
v4.7 adds a deterministic Critical / Global Breaking layer to the v4.6 AI Priority Engine.
The OpenAI model still ranks editorial urgency, but major terror/disaster safety-net rules are
implemented locally so they continue to work if the OpenAI API key is missing or the API request fails.

CRITICAL EVENT PRIORITY
Default hard floors when Critical terror/disaster rules are enabled:
  Major US terror attack                       99+ / ASAP eligible
  Major US mass-casualty / aviation event      98+ / ASAP eligible
  Major US catastrophic disaster               98+ / ASAP eligible
  Major international terror attack            96+ / ASAP eligible
  Major international aviation/mass casualty   95+ / ASAP eligible
  Globally significant catastrophic disaster   94+ / ASAP eligible
  Suspected/unverified terror report            90+ / NO forced emergency-ASAP

The AI can still score an event higher, but Python owns all queue changes.

DISASTER SCALE CHECKS
The hard rule does NOT treat every weather story or small earthquake as critical. It looks for
scale/impact signals such as major/catastrophic/deadly, large casualties, mass evacuation,
widespread destruction, a severe earthquake magnitude (6.5+), Category 4/5 hurricanes/cyclones,
EF4/EF5 tornadoes, or very large wildfire acreage.

TERROR / ATTACK SAFETY
The detector requires actual terror/terrorism language plus an incident signal. Ordinary political
language such as "Trump attacks Democrats" does not trigger the terror rule.
Possible/suspected/unconfirmed terror motives are marked separately and are blocked from automatic
emergency-ASAP treatment until they are treated as a confirmed critical event by the source text.

QUEUE BEHAVIOR
- Confirmed critical events can take the ASAP slot when Breaking can jump ASAP is enabled.
- Lower-priority future stories are moved later, not deleted.
- A routine sports/soccer story can be pushed below critical news, Trump news, and stronger politics.
- Already-started retruth cycles (count_done > 0) are never rescheduled.
- Existing hard cutoff/end times remain authoritative.

AUTO RETRUTH CONTROLS
The Auto Retruth tab now includes:
  Critical terror / disaster hard rules   ON/OFF
  US critical minimum                     default 98
  Global critical minimum                 default 94

Existing v4.6 controls remain available: AI ranking, queue reshuffle, Breaking ASAP, Trump floor,
breaking-politics floor, model, threshold, ASAP delay, queue window and AI token counter.

SCHEDULE DISPLAY
Critical rows are visibly tagged, for example:
  [P99 CRITICAL:US_TERROR/BREAKING] ...
  [P96 CRITICAL:GLOBAL_TERROR/BREAKING] ...
  [P94 CRITICAL:GLOBAL_MAJOR_DISASTER/BREAKING] ...

COMPATIBILITY
v4.5 category filters and newest/oldest ordering are preserved.
v4.6 AI scoring, token tracking and queue safety behavior are preserved.
The supplied package preserves your existing config, schedule and history files.
