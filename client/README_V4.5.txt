V4.5 Auto Retruth: category + start-order controls
==================================================

Open the Auto Retruth tab.

Website categories to retruth
-----------------------------
- Blank = all website categories.
- Enter one category, e.g. Politics.
- Or multiple categories separated by commas, e.g. Politics, US News, World.
- The app looks at the linked website article and uses RSS/article metadata to identify its category.
- If a category cannot be identified during a filtered scan, that source post is left unprocessed so a later scan can retry it.

Start scheduling from
---------------------
- Newest source post first (default): the latest detected source/web article gets the first bulk retruth slot.
- Oldest source post first: the oldest matching post in the current fetched source window gets the first bulk slot.

The normal "Delay between newly detected posts" still controls the spacing between first retruths in a bulk batch.
