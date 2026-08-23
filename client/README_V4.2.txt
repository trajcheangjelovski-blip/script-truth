TRUTH SOCIAL SCHEDULER v4.2 - ENGAGER FOLLOW + MANUAL UNFOLLOW
================================================================

WHAT CHANGED
------------
The two workflows are now deliberately separated:

1. ENGAGEMENT tab = FOLLOW engagers
   - Reads the engagement data collected by "Who engages with me".
   - Automatically follows eligible engagers when enabled.
   - Minimum reactions before follow is configurable (default 1 for new configs).
   - Lookback period, follows/run, follows/day, and random follow delay are configurable.
   - Optional follow-back AI message remains available.
   - This workflow DOES NOT automatically unfollow anyone.

2. FOLLOWERS tab = MANUAL follower/non-follower cleanup
   - Nothing runs in the background.
   - Click "Scan account now" first.
   - Review Mutual, Not following me back, Unknown, or All.
   - "Unfollow selected" removes only rows you selected.
   - "Unfollow ALL non-followers" removes only rows confirmed as NOT following back.
   - Mutual and Unknown rows are never included in the ALL action.
   - A fresh scan in the current app session is required before unfollowing.
   - Random delay between unfollows is configurable.
   - The ALL button can protect verified accounts and excluded @handles.

UPGRADE SAFETY
--------------
v4.2 disables the old automatic no-follow-back cleanup setting inside the engager
workflow when config.json is loaded. It also disables the old background Followers
cleanup setting. This prevents an old v4.0/v4.1 config from unexpectedly unfollowing
people after the upgrade.

RECOMMENDED ENGAGER SETTINGS
----------------------------
Enable automatic engager following: ON
Dry run: ON for the first test, then OFF when satisfied
Minimum reactions before follow: 1 to 3
Lookback: 7 to 30 days
Check every: 3 to 6 hours
Follows/run: choose a conservative amount for your account
Follows/day: choose your daily cap
Random follow delay: e.g. 30 to 90 seconds
Optional AI follow-back message: OFF unless you specifically want it

RECOMMENDED UNFOLLOW WORKFLOW
-----------------------------
1. Open Followers.
2. Choose the account.
3. Set the scan depth (50,000 means effectively all for most accounts).
4. Set the random unfollow delay, for example 20 to 60 seconds.
5. Click Scan account now.
6. Inspect "Not following me back".
7. Click "Unfollow ALL non-followers" or select individual rows.
8. Confirm the action.
9. Leave the program running while the delayed batch finishes.

FILES TO KEEP WHEN UPGRADING
----------------------------
Keep your existing:
  config.json
  schedule.json
  engagement_stats.json
  engager_followup_history.json
  ai_comment_history.json
  rss_autopost_history.json
  rss_autopost_posts.json
  auto_retruth_history.json
  follower_manager_state.json

Do not replace your real config.json with config.example.json.
