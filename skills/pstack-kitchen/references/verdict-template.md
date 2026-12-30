# Verdict NNN: <slug>

status: clean | reject | inconclusive
units: <the packet's units: line, copied as it is (`landing` for a landing packet, `landed` for a landed one)>
range: <base>..<head>
verifier: <your agent kind and model>
verifier-agent: <copy the verifier-agent: line from the packet>

## Findings

<A `Context: units between` section of the packet lists units you were not
asked to verify; a finding never rests on one of them.>

<For reject: one numbered finding per broken Acceptance line or regression,
each naming the acceptance line or behaviour, what happened instead, and the
Evidence block that shows it. For clean: "none". For inconclusive: what you
could not reach and why (a missing prerequisite, a harness gap), and the
route you tried. A test in the range with a mask or normalisation that states
no reason, or a subprocess with no bound, is a finding too.>

## Evidence

<One block per claim: the command or the drive, then its output verbatim or
the relevant excerpt with the omitted line count. Screenshots and logs by
path in the packet's `evidence:` directory: `<evidence dir>/verifier/x.png` for
a file you kept as `.verifier/x.png`, `<evidence dir>/artifacts/y.png` for a
screenshot saved as `.amp/in/artifacts/y.png` (kitchen.sh copies them there,
because the scratch is removed; `.pid`, `.tmp`, `.lock` and `.tgz` files and
files with credentials are not kept). A claim without a block here does not count; kitchen.sh rejects a
verdict with no command output.>

```
$ <command>
<output>
```

## Flows driven

<One line per profile the range touches: the flow you drove on the real
surface (the command, URL or screen) and the Evidence block that shows it, or
the reason none applies ("no user-facing flow"). A landing verdict that names
no flow for a touched profile has proved only that the commands pass.>

## Folded Acceptance

<A landing verdict answers every line of each `## Acceptance: unit ...`
section of the packet, the units that had no clean verdict of their own: the
line, then `held` or `broken`, and the Evidence block that shows it. "none"
when the packet has no such section. A line left unanswered is a line not
proved, and the review reads this section.>

## Breaks

<One line per id in the packet's Breaks section: `001.1: caught`, or
`001.1: missed` (the proof still passed: a finding, and a reject), then the
Evidence block that quotes the failure, and the edit you made when it was not
the one named. "none" when the packet has no such section.>

## Not covered

<Acceptance lines or surfaces you did not exercise, and why, or "none".>

## Lessons

<One line per lesson the packet lists: `L001: held`, or `L001: hit <what
recurred>`. "none" when the packet lists none.>

Never paste credentials, tokens, private keys, `.env` content, env dumps, Authorization headers or raw command output that holds them; write `[REDACTED: <kind>]`.
