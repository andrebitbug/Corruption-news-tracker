# Corruption watch collector (version 2)

Lists corruption-related news from a news index (GDELT) and, if you want, from RSS feeds or your own CSV.
Everything found is listed. Each item starts as "unvalidated" and you check it.

## What runs
- gdelt.json   the GDELT searches (keywords, country, how far back). First run looks back 90 days, later runs 3 days.
- feeds.json   optional RSS feeds, empty by default. Only add feeds you are allowed to read.
- collect.py   does the collecting, place matching and tagging.

## Check items (validation)
1. After each run, open site/data/validation-sheet.csv (also linked at the bottom of the map page).
2. In the status column write validated or rejected. In place_fixed write "City, Province" to correct or add a place. You can also change type and stage.
3. Save the file as pipeline/validated.csv in the repository (upload it on GitHub).
4. The next run applies your answers. Rejected items are hidden by default. Items without a place are not on the map until you give them one.

## Add older articles
GDELT's search keeps about 3 months. For older articles, make a CSV with the columns date, headline, url, outlet and run:
    python3 collect.py --import-csv my-list.csv
They go through the same place matching and checking.

## Test without internet
    python3 collect.py --gdelt-file tests/fixture-gdelt.json
(the headlines in tests/ are invented)

## Limits
- Matching uses the headline only, so many items will need a place from you.
- Tags come from keyword rules and will make mistakes. A report is an allegation unless the stage says otherwise.
- The GDELT connection has not been tested against the live service yet. If the first run lists 0 items, send me the log.
