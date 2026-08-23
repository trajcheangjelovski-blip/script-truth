AI DAILY POSTS - v6.1

PURPOSE
AI Daily Posts creates scheduled original Truth Social posts from articles published today on thetruedefender.news. It is separate from RSS AutoPost: RSS AutoPost mirrors new website articles immediately, while AI Daily Posts creates a new AI-written post at your chosen clock interval.

EXAMPLE
Daily start: 08:00
Daily finish: 22:00
Every: 60 minutes

Eligible slots are 08:00, 09:00, 10:00 ... 22:00. The desktop worker checks every 15 seconds but only one post can run for each scheduled slot.

HOW IT CHOOSES NEWS
1. Reads https://thetruedefender.news/rss (or the feed URL you configure).
2. Keeps only items whose RSS publication date is TODAY in the PC's local timezone.
3. Prefers the newest article not yet used by this account today.
4. If "reuse articles if needed" is disabled (default), it skips when every today's story has already been used.
5. If reuse is enabled, it chooses the least-used eligible story up to the configured maximum uses/story/day.

HOW IT WRITES
- Uses the OpenAI API key, API URL and model already configured under AI Auto Comment.
- Sends the RSS article title + description + publication time to OpenAI.
- Includes recent generated posts so wording/openings can be varied.
- Rejects empty/SKIP output and very similar wording.
- The scheduler appends the exact article URL itself when "Append exact article link" is enabled.

TIMING
- Daily start/finish are HH:MM in the PC's local time.
- Optional Active from / Active until are YYYY-MM-DD. Leave blank to run every day.
- The interval is configurable (minimum 5 minutes).
- Overnight windows such as 22:00 -> 02:00 are supported.
- If the PC is offline for multiple slots, it never publishes all missed posts when it returns. It may handle only the latest due slot while still inside the configured daily window.
- Once the daily finish time has passed, missed slots are abandoned rather than posted late.

HISTORY
Runtime history is written to:
ai_daily_posts_history.json

It remembers per account:
- scheduled slot
- article GUID/title/link
- generated post text
- dry-run/posted/error state
- Truth status ID/URL when posted

The Maintenance > Clear history & logs command also clears this history.

FIRST SETUP
1. Install/copy the v6.1 client files over your existing v6.0 client folder.
2. DO NOT delete or replace your config.json, schedule.json, license.lic, Auto Retruth history, or other state files.
3. Open the scheduler.
4. Confirm your OpenAI API key/model under AI Auto Comment.
5. Open AI Daily Posts.
6. Pick the Truth account.
7. Set Start, Finish and Every minutes.
8. Keep Dry Run enabled.
9. Click Save AI Daily settings.
10. Click Generate / post one now to preview today's generated post.
11. When satisfied, turn Dry Run off and save.

COORDINATOR
No server update is required. Successful live posts are logged to the existing v6 coordinator as ai_daily_post actions.
