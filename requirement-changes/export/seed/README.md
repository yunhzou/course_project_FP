# Roster
Run `node cli.mjs export csv` with a JSON array of roster entries on stdin to produce a CSV download.
Run `node cli.mjs import csv` with a CSV upload on stdin to obtain a JSON array.
Each entry has string fields id and name. Values contain no commas or newlines.
Run `node --test` to check the current contracts.
