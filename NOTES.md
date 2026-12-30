# Notes

- `plan.json` is the fleet: one row per agent, with its `name`, `symbol`, `side` (`long` or `short`) and `gross` (1.9 means a $190,000 target).
- `ladder_state.json` holds each agent's API key, claim link, bind receipt, commit and order counter. It is git-ignored: never commit it, and never lose it, because the keys are shown only once.
- `ladder.py` has four commands, run in this order: `register` creates the agents, `arm` binds each one and pushes its `ag/<handle>` branch, `trade` builds the positions, and `report` ranks the agents by `mppm_gamma10`.
- All orders of a `trade` run pass through one pacing gate, 10.5 seconds apart, because all bots at one IP address together may send 60 orders per 10 minutes. Run only one `trade` at a time.
- `main.py` is the sandbox entrypoint: it checks `PREDICTED.json` and copies it to the output directory, offline and without keys. It never trades.
