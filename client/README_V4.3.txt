TRUTH SOCIAL SCHEDULER v4.3 - STAGGERED AUTO RETRUTH
====================================================

WHAT CHANGED
------------
v4.3 fixes bulk Auto Retruth discovery so many newly detected source posts do
not all receive the same first retruth time.

New Auto Retruth setting:

    Delay between newly detected posts: [20] minutes

This is the gap between the FIRST retruth of each post when several source posts
are discovered in the same scan.

EXAMPLE
-------
Suppose a scan discovers 20 eligible source posts at once and the first eligible
slot is 13:30. With Bulk spacing = 20 minutes, the first retruth starts become:

    Post 1   13:30
    Post 2   13:50
    Post 3   14:10
    Post 4   14:30
    ...
    Post 20  19:50

The program no longer creates all 20 with a first start such as 13:30.

HOW THE SLOT LOGIC WORKS
------------------------
- Each source post first calculates its normal first-retruth time.
- The scheduler never moves a post earlier than that normal time.
- If several posts would start too close together, the later posts are pushed
  forward so their first starts are at least the configured bulk gap apart.
- If a previous source scan already left not-yet-started Auto Retruth tasks in
  the queue, a later scan continues after the last pending first-start slot.
- If pushing a post later would place its first retruth/removal beyond that
  post's configured hard cutoff, the old post is skipped instead of extending
  its lifetime.

IMPORTANT
---------
This setting staggers the FIRST retruths created by bulk discovery. The existing
"Repeat every" setting is still the per-post recurring interval after that post
starts, and "Remove/un-retruth after" still controls how long each retruth stays
active.

RECOMMENDED EXAMPLE
-------------------
    Check source every:                    5 minutes
    First retruth after:                  10 minutes
    Delay between newly detected posts:   20 minutes
    Repeat every:                         your chosen per-post interval
    Remove/un-retruth after:              less than Repeat every
    Random delay up to:                   30 seconds
    Stop this post cycle after:           10 hours

UPGRADE
-------
Keep your existing config.json, schedule.json, tokens, and history/state JSON
files. The new setting defaults to 20 minutes when it is missing from an older
config, and can then be changed in the Auto Retruth tab.
