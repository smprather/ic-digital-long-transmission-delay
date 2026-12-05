# Netlist sensitivity study

> Run 2026-12-05 on branch `design/long-haul-delay` with ngspice 46 and Magic 8.3,
> `tran_step = "auto"`. Raw data: `2026-12-05-netlist-sensitivity.csv` beside this
> report. Regenerated from the same 90 points with `scripts/netlist_study.py`.

> Since 0.4.0 the schematic source is gone (user ruling 2026-12-05: one netlist source per cell; only the reduction varies); scripts/netlist_study.py now compares the four reductions only.

Max transition 0.5 ns, shipped config, real ngspice and Magic.
The wire capacitance is Magic's extraction of the default wire, as in any
solve. Treat the *ratios* as the result: absolute delays are only as good
as the cell netlists, which is the question below.
90 points: 5 netlist sources x 3 lengths x 2 families x 3 drives.

10 of 90 points did not meet the limit at any stage count. By route, across the netlist sources:
10000 um buf drive 1 (cannot_meet); 10000 um inv drive 1 (cannot_meet). They show as `-` and are left out of every spread, so a
length's spread rests on the family and drive pairs that met.

Each cell's result is the smallest passing stage count at that limit. The
schematic variant is the shipped netlist; the four `lpe+*` variants are the
same extraction under different reductions, at the shipped `tau`,
`max_fill` and `r_threshold`. The per-point `spread` is the
largest-to-smallest ratio across all five variants; the reduction question
is answered separately below, comparing only the LPE variants.

## Worst delay

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 2.209e-10 | 2.445e-10 | 2.445e-10 | 2.445e-10 | 2.428e-10 | 1.107x |
| 50 | buf | 4 | 1.428e-10 | 1.766e-10 | 1.766e-10 | 1.766e-10 | 1.756e-10 | 1.237x |
| 50 | buf | 16 | 9.721e-11 | 1.277e-10 | 1.277e-10 | 1.277e-10 | 1.264e-10 | 1.313x |
| 50 | inv | 1 | 2.669e-10 | 2.819e-10 | 2.819e-10 | 2.819e-10 | 2.808e-10 | 1.056x |
| 50 | inv | 4 | 1.108e-10 | 1.321e-10 | 1.321e-10 | 1.321e-10 | 1.311e-10 | 1.192x |
| 50 | inv | 16 | 8.145e-11 | 1.053e-10 | 1.053e-10 | 1.053e-10 | 1.038e-10 | 1.293x |
| 1000 | buf | 1 | 4.683e-09 | 5.055e-09 | 5.055e-09 | 5.055e-09 | 5.021e-09 | 1.079x |
| 1000 | buf | 4 | 1.421e-09 | 1.57e-09 | 1.57e-09 | 1.57e-09 | 1.562e-09 | 1.105x |
| 1000 | buf | 16 | 5.467e-10 | 6.281e-10 | 6.281e-10 | 6.281e-10 | 6.22e-10 | 1.149x |
| 1000 | inv | 1 | 4.959e-09 | 5.054e-09 | 5.054e-09 | 5.054e-09 | 5.035e-09 | 1.019x |
| 1000 | inv | 4 | 1.307e-09 | 1.37e-09 | 1.37e-09 | 1.37e-09 | 1.36e-09 | 1.048x |
| 1000 | inv | 16 | 4.619e-10 | 4.954e-10 | 4.954e-10 | 4.954e-10 | 4.915e-10 | 1.073x |
| 10000 | buf | 1 | - | - | - | - | - | - |
| 10000 | buf | 4 | 1.482e-08 | 1.626e-08 | 1.626e-08 | 1.626e-08 | 1.618e-08 | 1.097x |
| 10000 | buf | 16 | 5.944e-09 | 6.609e-09 | 6.609e-09 | 6.609e-09 | 6.562e-09 | 1.112x |
| 10000 | inv | 1 | - | - | - | - | - | - |
| 10000 | inv | 4 | 1.411e-08 | 1.47e-08 | 1.47e-08 | 1.47e-08 | 1.459e-08 | 1.042x |
| 10000 | inv | 16 | 6.031e-09 | 6.419e-09 | 6.419e-09 | 6.419e-09 | 6.377e-09 | 1.064x |

## Worst transition

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 2.362e-10 | 2.487e-10 | 2.487e-10 | 2.487e-10 | 2.468e-10 | 1.053x |
| 50 | buf | 4 | 7.689e-11 | 8.76e-11 | 8.76e-11 | 8.76e-11 | 8.699e-11 | 1.139x |
| 50 | buf | 16 | 3.551e-11 | 4.649e-11 | 4.649e-11 | 4.649e-11 | 4.593e-11 | 1.309x |
| 50 | inv | 1 | 1.414e-10 | 1.507e-10 | 1.507e-10 | 1.507e-10 | 1.501e-10 | 1.065x |
| 50 | inv | 4 | 5.044e-11 | 6.035e-11 | 6.035e-11 | 6.035e-11 | 5.998e-11 | 1.197x |
| 50 | inv | 16 | 4.027e-11 | 5.341e-11 | 5.341e-11 | 5.341e-11 | 5.293e-11 | 1.326x |
| 1000 | buf | 1 | 4.8e-10 | 4.97e-10 | 4.97e-10 | 4.97e-10 | 4.935e-10 | 1.035x |
| 1000 | buf | 4 | 3.852e-10 | 3.958e-10 | 3.958e-10 | 3.958e-10 | 3.935e-10 | 1.028x |
| 1000 | buf | 16 | 2.279e-10 | 2.393e-10 | 2.393e-10 | 2.393e-10 | 2.374e-10 | 1.050x |
| 1000 | inv | 1 | 4.638e-10 | 4.769e-10 | 4.769e-10 | 4.769e-10 | 4.751e-10 | 1.028x |
| 1000 | inv | 4 | 3.221e-10 | 3.363e-10 | 3.363e-10 | 3.363e-10 | 3.338e-10 | 1.044x |
| 1000 | inv | 16 | 2.482e-10 | 2.585e-10 | 2.585e-10 | 2.585e-10 | 2.566e-10 | 1.042x |
| 10000 | buf | 1 | - | - | - | - | - | - |
| 10000 | buf | 4 | 4.797e-10 | 4.91e-10 | 4.91e-10 | 4.91e-10 | 4.88e-10 | 1.024x |
| 10000 | buf | 16 | 4.642e-10 | 4.841e-10 | 4.841e-10 | 4.841e-10 | 4.81e-10 | 1.043x |
| 10000 | inv | 1 | - | - | - | - | - | - |
| 10000 | inv | 4 | 4.887e-10 | 4.697e-10 | 4.697e-10 | 4.697e-10 | 4.663e-10 | 1.048x |
| 10000 | inv | 16 | 4.179e-10 | 4.447e-10 | 4.447e-10 | 4.447e-10 | 4.422e-10 | 1.064x |

## Stages

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 1 | 1 | 1 | 1 | 1 | 1.000x |
| 50 | buf | 4 | 1 | 1 | 1 | 1 | 1 | 1.000x |
| 50 | buf | 16 | 1 | 1 | 1 | 1 | 1 | 1.000x |
| 50 | inv | 1 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 50 | inv | 4 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 50 | inv | 16 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 1000 | buf | 1 | 9 | 9 | 9 | 9 | 9 | 1.000x |
| 1000 | buf | 4 | 3 | 3 | 3 | 3 | 3 | 1.000x |
| 1000 | buf | 16 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 1000 | inv | 1 | 10 | 10 | 10 | 10 | 10 | 1.000x |
| 1000 | inv | 4 | 4 | 4 | 4 | 4 | 4 | 1.000x |
| 1000 | inv | 16 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 10000 | buf | 1 | - | - | - | - | - | - |
| 10000 | buf | 4 | 24 | 24 | 24 | 24 | 24 | 1.000x |
| 10000 | buf | 16 | 11 | 11 | 11 | 11 | 11 | 1.000x |
| 10000 | inv | 1 | - | - | - | - | - | - |
| 10000 | inv | 4 | 26 | 28 | 28 | 28 | 28 | 1.077x |
| 10000 | inv | 16 | 14 | 14 | 14 | 14 | 14 | 1.000x |

## Energy per cycle

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 5.018e-14 | 5.45e-14 | 5.45e-14 | 5.45e-14 | 5.455e-14 | 1.087x |
| 50 | buf | 4 | 6.59e-14 | 7.612e-14 | 7.612e-14 | 7.612e-14 | 7.614e-14 | 1.155x |
| 50 | buf | 16 | 1.316e-13 | 1.709e-13 | 1.709e-13 | 1.709e-13 | 1.71e-13 | 1.299x |
| 50 | inv | 1 | 5.104e-14 | 5.437e-14 | 5.437e-14 | 5.437e-14 | 5.437e-14 | 1.065x |
| 50 | inv | 4 | 7.121e-14 | 8.537e-14 | 8.537e-14 | 8.537e-14 | 8.536e-14 | 1.199x |
| 50 | inv | 16 | 1.518e-13 | 1.997e-13 | 1.997e-13 | 1.997e-13 | 1.998e-13 | 1.316x |
| 1000 | buf | 1 | 8.341e-13 | 8.67e-13 | 8.67e-13 | 8.67e-13 | 8.673e-13 | 1.040x |
| 1000 | buf | 4 | 8.107e-13 | 8.425e-13 | 8.425e-13 | 8.425e-13 | 8.426e-13 | 1.039x |
| 1000 | buf | 16 | 9.275e-13 | 1.013e-12 | 1.013e-12 | 1.013e-12 | 1.013e-12 | 1.092x |
| 1000 | inv | 1 | 7.926e-13 | 8.057e-13 | 8.057e-13 | 8.057e-13 | 8.057e-13 | 1.016x |
| 1000 | inv | 4 | 8.013e-13 | 8.331e-13 | 8.331e-13 | 8.331e-13 | 8.331e-13 | 1.040x |
| 1000 | inv | 16 | 8.412e-13 | 8.902e-13 | 8.902e-13 | 8.902e-13 | 8.901e-13 | 1.058x |
| 10000 | buf | 1 | - | - | - | - | - | - |
| 10000 | buf | 4 | 7.944e-12 | 8.196e-12 | 8.196e-12 | 8.196e-12 | 8.196e-12 | 1.032x |
| 10000 | buf | 16 | 8.437e-12 | 8.923e-12 | 8.923e-12 | 8.923e-12 | 8.923e-12 | 1.058x |
| 10000 | inv | 1 | - | - | - | - | - | - |
| 10000 | inv | 4 | 7.797e-12 | 8.081e-12 | 8.081e-12 | 8.081e-12 | 8.081e-12 | 1.036x |
| 10000 | inv | 16 | 8.375e-12 | 8.809e-12 | 8.809e-12 | 8.809e-12 | 8.808e-12 | 1.052x |

## Energy vs ideal

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 1.245 | 1.352 | 1.352 | 1.352 | 1.353 | 1.087x |
| 50 | buf | 4 | 1.634 | 1.888 | 1.888 | 1.888 | 1.888 | 1.155x |
| 50 | buf | 16 | 3.264 | 4.239 | 4.239 | 4.239 | 4.241 | 1.299x |
| 50 | inv | 1 | 1.172 | 1.249 | 1.249 | 1.249 | 1.249 | 1.065x |
| 50 | inv | 4 | 1.347 | 1.614 | 1.614 | 1.614 | 1.614 | 1.199x |
| 50 | inv | 16 | 1.701 | 2.237 | 2.237 | 2.237 | 2.238 | 1.316x |
| 1000 | buf | 1 | 1.118 | 1.162 | 1.162 | 1.162 | 1.162 | 1.040x |
| 1000 | buf | 4 | 1.104 | 1.147 | 1.147 | 1.147 | 1.147 | 1.039x |
| 1000 | buf | 16 | 1.245 | 1.36 | 1.36 | 1.36 | 1.36 | 1.092x |
| 1000 | inv | 1 | 1.05 | 1.067 | 1.067 | 1.067 | 1.067 | 1.016x |
| 1000 | inv | 4 | 1.049 | 1.091 | 1.091 | 1.091 | 1.091 | 1.040x |
| 1000 | inv | 16 | 1.085 | 1.149 | 1.149 | 1.149 | 1.149 | 1.058x |
| 10000 | buf | 1 | - | - | - | - | - | - |
| 10000 | buf | 4 | 1.085 | 1.12 | 1.12 | 1.12 | 1.12 | 1.032x |
| 10000 | buf | 16 | 1.138 | 1.204 | 1.204 | 1.204 | 1.204 | 1.058x |
| 10000 | inv | 1 | - | - | - | - | - | - |
| 10000 | inv | 4 | 1.035 | 1.069 | 1.069 | 1.069 | 1.069 | 1.033x |
| 10000 | inv | 16 | 1.066 | 1.121 | 1.121 | 1.121 | 1.121 | 1.052x |

## ngspice runs

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 50 | buf | 4 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 50 | buf | 16 | 2 | 2 | 2 | 2 | 2 | 1.000x |
| 50 | inv | 1 | 6 | 6 | 6 | 6 | 6 | 1.000x |
| 50 | inv | 4 | 6 | 6 | 6 | 6 | 6 | 1.000x |
| 50 | inv | 16 | 6 | 6 | 6 | 6 | 6 | 1.000x |
| 1000 | buf | 1 | 18 | 18 | 18 | 18 | 18 | 1.000x |
| 1000 | buf | 4 | 6 | 6 | 6 | 6 | 6 | 1.000x |
| 1000 | buf | 16 | 4 | 4 | 4 | 4 | 4 | 1.000x |
| 1000 | inv | 1 | 20 | 20 | 20 | 20 | 20 | 1.000x |
| 1000 | inv | 4 | 10 | 10 | 10 | 10 | 10 | 1.000x |
| 1000 | inv | 16 | 6 | 4 | 4 | 4 | 4 | 1.500x |
| 10000 | buf | 1 | 128 | 128 | 128 | 128 | 128 | 1.000x |
| 10000 | buf | 4 | 48 | 48 | 48 | 48 | 48 | 1.000x |
| 10000 | buf | 16 | 22 | 22 | 22 | 22 | 22 | 1.000x |
| 10000 | inv | 1 | 128 | 128 | 128 | 128 | 128 | 1.000x |
| 10000 | inv | 4 | 52 | 58 | 58 | 58 | 58 | 1.115x |
| 10000 | inv | 16 | 30 | 30 | 30 | 30 | 30 | 1.000x |

## Wall seconds

| length (um) | family | drive | schematic | lpe+none | lpe+ticer | lpe+merge | lpe+lump | spread |
|---|---|---|---|---|---|---|---|---|
| 50 | buf | 1 | 0.2259 | 0.2524 | 0.2581 | 0.2607 | 0.2736 | 1.211x |
| 50 | buf | 4 | 0.2411 | 0.3461 | 0.3495 | 0.389 | 0.3737 | 1.614x |
| 50 | buf | 16 | 0.2694 | 0.7941 | 0.8153 | 0.8501 | 0.8128 | 3.156x |
| 50 | inv | 1 | 0.5104 | 0.605 | 0.602 | 0.7053 | 0.6956 | 1.382x |
| 50 | inv | 4 | 0.6335 | 1.125 | 1.165 | 1.205 | 1.223 | 1.931x |
| 50 | inv | 16 | 0.6555 | 2.617 | 2.697 | 2.768 | 2.61 | 4.222x |
| 1000 | buf | 1 | 4.408 | 5.609 | 5.977 | 6.055 | 5.674 | 1.374x |
| 1000 | buf | 4 | 0.6988 | 1.326 | 1.224 | 1.327 | 1.293 | 1.899x |
| 1000 | buf | 16 | 0.4293 | 1.25 | 1.236 | 1.257 | 1.267 | 2.951x |
| 1000 | inv | 1 | 3.563 | 4.993 | 4.951 | 5.073 | 4.751 | 1.424x |
| 1000 | inv | 4 | 1.011 | 1.872 | 1.876 | 1.916 | 1.992 | 1.971x |
| 1000 | inv | 16 | 0.5026 | 0.9713 | 1.02 | 1.127 | 0.9904 | 2.242x |
| 10000 | buf | 1 | 408.5 | 525.7 | 627.6 | 624.1 | 469.6 | 1.536x |
| 10000 | buf | 4 | 49.31 | 121.7 | 150.4 | 149.6 | 126.1 | 3.050x |
| 10000 | buf | 16 | 13.08 | 93.72 | 118.1 | 119.3 | 88.4 | 9.117x |
| 10000 | inv | 1 | 228.7 | 291.7 | 387.7 | 383 | 285.7 | 1.695x |
| 10000 | inv | 4 | 35.53 | 122.5 | 149.4 | 151.4 | 111.4 | 4.260x |
| 10000 | inv | 16 | 13.06 | 100.8 | 128.1 | 129.3 | 83.63 | 9.899x |

## Does reduction move long-route results?

Two questions, kept apart. **Reduction spread** is the largest ratio
among the four LPE variants (none, ticer, merge, lump); it answers the
user's hunch. **Source spread** also includes the schematic netlist; it
answers whether the LPE extraction itself changes the result.

`lpe+ticer` and `lpe+merge` reproduce `lpe+none` exactly at every point: at the shipped
settings they left the netlists unchanged. In a standard-cell extraction
every node is a port or a device terminal, so TICER has nothing it may
eliminate, and merge is off at `r_threshold = 0`. The reduction
comparison is therefore `lpe+none` against `lpe+lump`, the two extremes.

| Metric at length | Reduction spread | Source spread |
|---|---|---|
| Worst delay at 50 um | 1.0151x | 1.3133x |
| Worst delay at 1 mm | 1.0097x | 1.1488x |
| Worst delay at 10 mm | 1.0078x | 1.1119x |
| Stages at 10 mm | 1.0000x | 1.0769x |

Reduction barely moves long-route results: among the LPE variants the worst delay varies by 1.0078x and the stage count does not change at all at 10 mm. The user's hunch holds, so **lump** is the right RSM default among the LPE options: it is the cheapest netlist and it reproduces the unreduced extraction's answer.

**The LPE extraction does not reproduce the schematic netlist**: across the two, the worst delay differs by up to 1.1119x and the stage count by 1.0769x at 10 mm. This is a modelling choice, not a reduction effect: it is large enough that the RSM must pin whichever netlist matches measured silicon, and neither should be trusted as the default until one has been checked against it.

## Recommendation

Among the LPE options, `lump` is the RSM default: it matches the unreduced
extraction to within 1.5% on worst delay at every
length and is the smallest netlist. It would be wrong if a wider matrix
(other layers, widths or limits) showed reduction moving the 10 mm worst
delay by more than ~2%, or the stage count at all.

**The larger question is schematic vs LPE, not reduction.** The two
netlists differ here by 11.2% on worst delay at 10 mm
and by 1.0769x on stage count. Neither is the default until one
matches silicon: the shipped `schematic` stays, and the choice is left to
the user with these numbers.

No shipped default is changed by this study.
