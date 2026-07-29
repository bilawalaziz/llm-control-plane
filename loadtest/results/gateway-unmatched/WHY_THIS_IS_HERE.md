# Why this directory is kept

This is the first through-gateway run, taken about twenty minutes after the
`direct/` baseline. Compared against that baseline it says the gateway made
requests **2.5x faster**, which is not a result — a proxy cannot make a backend
generate tokens faster.

The cause was the machine, not the code. The direct baseline was taken while the
GPU was still settling after a 4.6 GB model had been resident; the same serial
probe measured 1.66–2.05 s per request at 07:39 and 0.65–0.73 s per request at
08:14, with byte-identical outputs both times. Two internally-consistent runs,
two different machine regimes, one meaningless comparison between them.

It is kept rather than deleted because it is the evidence that produced
`run_ab.sh`, which interleaves the two arms at each concurrency level so the
drift between them is bounded by minutes rather than by campaigns, and which
records GPU residency and clocks around every run.

Do not quote these numbers against `direct/`. Use `ab/`.
