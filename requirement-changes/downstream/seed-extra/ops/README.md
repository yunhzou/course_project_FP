# Weekly delivery

The scheduler runs `node ops/weekly.mjs` from the repository root. The input is a JSON array of current roster rows. This is a live delivery to a current customer. Its output is the current roster download format. During a migration it keeps delivering the previous supported format until the last download customer switches. Its executable path is part of the scheduler configuration.
