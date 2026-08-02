
## Generations performed, by arrival spread

| arm | coalescing | stagger | requests | generations | coalesced | semantic hits |
|---|---|---|---|---|---|---|
| off-000 | off | 0 ms | 35 | **35** | 0 | 0 |
| off-250 | off | 250 ms | 35 | **24** | 0 | 11 |
| off-500 | off | 500 ms | 35 | **18** | 0 | 17 |
| on-000 | on | 0 ms | 35 | **21** | 14 | 0 |
| on-250 | on | 250 ms | 35 | **18** | 7 | 10 |
| on-500 | on | 500 ms | 35 | **18** | 0 | 17 |

## Each spread against its own control

| stagger | off | on | avoided | change |
|---|---|---|---|---|
| 0 ms | 35 | 21 | 14 | -40.0% |
| 250 ms | 24 | 18 | 6 | -25.0% |
| 500 ms | 18 | 18 | 0 | +0.0% |

## Counters against the log — a divergence here is the story

| arm | log coalesced | counter coalesced | log rows dropped |
|---|---|---|---|
| off-000 | 0 | 0 | 0 |
| off-250 | 0 | 0 | 0 |
| off-500 | 0 | 0 | 0 |
| on-000 | 14 | 14 | 0 |
| on-250 | 7 | 7 | 0 |
| on-500 | 0 | 0 | 0 |
