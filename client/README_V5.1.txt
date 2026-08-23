Truth Scheduler v5.1 - Traffic Rotation
=======================================

Why this version exists
-----------------------
v4.4 could create many independent retruth cycles. That gave broad exposure but
also caused many retruth actions and overlapping visible boosts.

v5.0 fixed the global spacing problem, but a pure priority queue can repeatedly
cycle the same two or three highest-scoring stories. That reduces content variety
and can saturate the same audience.

v5.1 keeps one global traffic budget and rotates more stories through it.

Recommended starting settings
-----------------------------
GLOBAL minimum between Auto Retruths: 10 minutes
Remove/un-retruth after:              8 minutes
Repeat every:                         60 minutes
Traffic Rotation:                     ON
Same-story cooldown:                  60 minutes
First-show bonus:                     16
Repeat penalty:                       4 per boost
Max boosts/story:                     5
Maximum active ranked stories:        10
Absolute ranked-story age:            8 hours

Expected pattern
----------------
Instead of:
P92 -> P88 -> P92 -> P88 -> P92 -> P88

Traffic Rotation aims for:
P92 -> P88 -> fresh P82 -> fresh P82 -> P72 -> P86 ...

The highest stories still return later, but not every 20 minutes. Breaking and
critical stories keep a shorter cooldown and can still take the next legal slot.

Important
---------
Removing a retruth reduces profile clutter, but it cannot guarantee that a feed
impression already delivered to followers disappears from their feed. The global
gap is therefore still the main anti-spam control.
