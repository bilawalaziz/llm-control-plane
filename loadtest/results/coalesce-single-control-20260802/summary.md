
## Generations performed, by arrival spread

| arm | coalescing | stagger | requests | generations | coalesced | semantic hits |
|---|---|---|---|---|---|---|
| off | off | 250 ms | 35 | **24** | 0 | 11 |
| on-000 | on | 0 ms | 35 | **23** | 12 | 0 |
| on-250 | on | 250 ms | 35 | **18** | 7 | 10 |
| on-500 | on | 500 ms | 35 | **18** | 0 | 17 |

## Against the control

| arm | generations | vs control | avoided |
|---|---|---|---|
| off | 24 | +0.0% | 0 |
| on-000 | 23 | -4.2% | 1 |
| on-250 | 18 | -25.0% | 6 |
| on-500 | 18 | -25.0% | 6 |

## Counters against the log — a divergence here is the story

| arm | log coalesced | counter coalesced | log rows dropped |
|---|---|---|---|
| off | 0 | 0 | 0 |
| on-000 | 12 | 12 | 0 |
| on-250 | 7 | 7 | 0 |
| on-500 | 0 | 0 | 0 |

**Refusals present**, so these arms are not measuring what they claim:
- off: 11 non-allow decisions
- on-000: 12 non-allow decisions
- on-250: 17 non-allow decisions
- on-500: 17 non-allow decisions
