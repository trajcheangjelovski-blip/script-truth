TRUTH SOCIAL SCHEDULER v4.1 - FRESH ENGAGEMENT TRACKING
========================================================

WHY THIS CHANGE
---------------
The old "Who engages with me" table used the current liker/retruther snapshot for
all cached posts. Because the strongest engagers naturally remain in those lists,
the same names could stay at the top after every refresh and make the module look
stuck even when the scan had actually updated.

Also, the liker/retruther endpoints do not provide a reaction timestamp. The old
view therefore used the POST date for likes/retruths, which is not the same as the
moment a person actually reacted.

NEW DEFAULT VIEW: RECENT DETECTED ACTIVITY
------------------------------------------
v4.1 compares every successful scan with the previous successful scan.

- A like appears as recent only when that account newly appears in a post's liker list.
- A retruth appears as recent only when that account newly appears in a post's retruther list.
- The detection time is stored locally in engagement_stats.json.
- The same unchanged liker/retruther is NOT added again on every refresh.
- If someone removes a reaction and later reacts again, the later appearance can be
  detected as a new event.
- Comments keep their real platform timestamps.

FIRST REFRESH AFTER UPGRADE
---------------------------
The first v4.1 refresh creates a BASELINE. Existing likes/retruths are remembered
but are deliberately NOT labelled as new because the platform does not tell us when
they originally happened.

After that baseline, future refreshes show genuine newly detected activity.

TWO VIEWS
---------
1. Recent detected activity (recommended/default)
   Best for seeing who is engaging NOW instead of repeatedly seeing old top names.

2. Current totals (legacy)
   Preserves the old snapshot view. This is still used internally by the existing
   engagement-score follow-up workflow so that upgrade behaviour remains compatible.

AUTOMATIC REFRESH INTERVAL
--------------------------
The Engagement tab now exposes the automatic refresh interval in hours. New configs
default to 6 hours. Existing configs keep their saved interval (often 24 hours) until
you change it.

For fresher results, 3-6 hours is a reasonable starting point. Remember that scanning
more posts and scanning more often makes more API requests.

OTHER FIXES
-----------
- Pagination now prefers the server-provided Link rel=next cursor when available.
- If a liker/retruther endpoint has a temporary error, the previous successful
  snapshot is preserved instead of being erased. That prevents a later successful
  scan from falsely treating all old engagers as new.
- The status line shows how many new likes, retruths and comments were found in the
  latest scan.
- Recent event history is bounded so the local cache cannot grow forever.

FILES TO KEEP
-------------
KEEP your existing:
  config.json
  schedule.json
  engagement_stats.json
  engager_followup_history.json
  ai_comment_history.json
  rss_autopost_history.json
  rss_autopost_posts.json
  auto_retruth_history.json
  follower_manager_state.json

v4.1 upgrades engagement_stats.json in place when the first new scan runs.
