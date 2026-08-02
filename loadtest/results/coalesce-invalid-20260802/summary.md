
## Generations performed, by arrival spread

| arm | coalescing | stagger | requests | generations | coalesced | semantic hits |
|---|---|---|---|---|---|---|
| off | off | 250 ms | 80010 | **10** | 8 | 0 |
| on-000 | on | 0 ms | 81277 | **8** | 9 | 0 |
| on-250 | on | 250 ms | 80644 | **8** | 14 | 0 |
| on-500 | on | 500 ms | 82402 | **8** | 13 | 0 |

## Against the control

| arm | generations | vs control | avoided |
|---|---|---|---|
| off | 10 | +0.0% | 0 |
| on-000 | 8 | -20.0% | 2 |
| on-250 | 8 | -20.0% | 2 |
| on-500 | 8 | -20.0% | 2 |

## Counters against the log — a divergence here is the story

| arm | log coalesced | counter coalesced | log rows dropped |
|---|---|---|---|
| off | 8 | 0 | 0 |
| on-000 | 9 | 0 | 0 |
| on-250 | 14 | 0 | 1347 |
| on-500 | 13 | 0 | 2043 |

**Refusals present**, so these arms are not measuring what they claim:
- off: 80000 non-allow decisions
- on-000: 81269 non-allow decisions
- on-250: 80636 non-allow decisions
- on-500: 82394 non-allow decisions
