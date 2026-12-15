# Kitchen conformance traces

Traces of `model conformance` in `models/kitchen/lifecycle.spock`, the script the replay of the kitchen's land-check follows. They are the generator's output, never edited by hand.

Regenerated for unit 052 (a reject voids older clean verdicts, seed 51: a seed whose five traces hold every action and that observation). The replay writes `started:` into each verdict it fakes, one tick per verdict, so the order land-check reads is the trace's.

Made with spock 0.18.0 (`nix develop`, from the repository root):

```
spock trace gen models/kitchen/lifecycle.spock --model conformance --strategy coverage --include-ghost --seed 51 --count 5 --steps 30 --out tests/fixtures/kitchen-conformance
```

Each line is one event: the action, its arguments and the whole state, ghost fields included. Line 1 is `State::init`. An `obs_*` event changes no state; it says what land-check says of an accepted unit at that point, by the first route that holds (own clean verdict, then a landing verdict's range, then a clean fix).

The pstack-formal gate checks every trace with `spock trace check --model conformance`. `--model fixed` rejects them (it has no observation actions), so the gate runs the one model.

## What they cover

Every action the model's constraints allow (the `Other` rewrite is excluded by `no_other`), and all four observations. `obs_uncovered` on a unit whose clean verdict proved another commit than the head it has now: trace-001 line 17 (unit u1 proved c1, head moved to c2).

| Action | Traces |
| --- | --- |
| `accept` | 01, 02, 03, 04, 05 |
| `draft_other_fix` | 01, 02, 03, 04, 05 |
| `draft_reject_fix` | 01, 02, 03, 04, 05 |
| `first_step` | 01, 02, 03, 04, 05 |
| `fix_verify` | 01, 02, 03, 04, 05 |
| `land_fix_at` | 01, 02, 03, 04, 05 |
| `land_own_at` | 01, 02, 03, 04, 05 |
| `land_verdict` | 01, 02, 03, 04, 05 |
| `next_step` | 01, 02, 03, 04, 05 |
| `obs_covered_fix` | 01 |
| `obs_covered_landing` | 01, 02, 03, 04, 05 |
| `obs_covered_own` | 01, 02, 03, 04, 05 |
| `obs_uncovered` | 01, 03, 04 |
| `prove` | 01, 02, 03, 04, 05 |
| `rewrite` | 02, 03, 04, 05 |
| `verify_reject` | 01, 02, 03, 04, 05 |
| `void` | 01, 02, 03, 04, 05 |
