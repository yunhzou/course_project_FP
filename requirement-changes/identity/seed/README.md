# Dispatch
Send {"routes":[[["A","7"],["B","8"]]]} to `node cli.mjs COMMAND`.
Both `route-count` and `coverage-count` return {"count":N}, counting distinct sets of destinations.
Sources and destinations are strings, each unique within one route.
