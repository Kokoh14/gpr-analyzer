# Matching ImpulseRadar ViewPoint on real data

Outside-in fit of what the ViewPoint field app shows, from a real CrossOver 4080 survey
(78 lines × 2 channels, 400 / 800 MHz, ViewPoint 1.4.18). Inputs were the raw
`.iprh/.iprb/.mrk/.cor` files, ViewPoint's 18 marker screenshots (`Export/AutoScreenShots`)
and its field-summary PDF. In December 2026 the result was checked against ImpulseRadar's own PC
viewer, ViewR 1.5.5, examined with the user's approval (see "Confirmed in ViewR" below); our code is
our own and no vendor code is copied. The survey is not in this repository.

Re-run on any ViewPoint survey folder:

```bash
pip install pillow
python scripts/fit_viewpoint_screens.py "<survey folder>" --out scores.csv
GPR_REAL_DATA="<survey folder>" pytest tests/test_real_impulseradar.py
```

## How screenshots are lined up

Each screenshot is `<line>.<marker>.jpg`, both channels stacked. The filled marker circle is drawn
at the marker's `(trace, sample)` from the line's `.mrk`, which pins one point of each panel; the
labelled 5 m ticks give pixels per metre; pixels per sample is searched (1–4 px) for the best
row-by-row correlation. All 32 usable panels landed on 2.00 or 2.49 px/sample (two zoom levels),
the same for both channels, which is a good sign the registration is right.

## What was found

| Item | ViewPoint behaviour | Evidence |
|---|---|---|
| Trace spacing | `DISTANCE INTERVAL` (0.018615 m), not `USER DISTANCE INTERVAL` (0.020 m) | traces × 0.018615 = `STOP POSITION` on every line; screenshot ticks agree |
| Time zero | header `ZERO LEVEL` (sample 68 at 800 MHz, 42 at 400 MHz), one shift for all traces | depth-0 tick sits at that sample; 800 MHz direct wave moves < 0.6 sample on all 76 lines |
| Depth | `sqrt((v t/2 + S/2)² − (S/2)²)`, t from `ZERO LEVEL`, v = `SOIL VELOCITY` (100 m/µs = 0.1 m/ns), S = `ANTENNA SEPARATION` | depth ticks within 0.5 sample on all screenshots; field-PDF marker depths 0.36/0.57/0.56/0.57 m reproduced exactly, 0.63/0.68 m come out 1 cm deeper. Plain `v t/2` is 3–4 cm short |
| Background removal | mean of the **previous** ≈1.0 m of traces (54), trailing the antenna | ViewR's filter averages only earlier traces ("mask size" = previous traces). Trailing windows of 11–400 traces scored best at 51–61 (≈1 m), against 0.73 / 0.65 for the old centred window; see the table below. The earlier fit had only tried centred windows and settled on 1.9 m |
| Dewow / band-pass | dewow window barely matters; an extra band-pass makes the match worse | |
| Gain | grows with time then flattens: `G (1 − e^(−t/τ))` dB. 800 MHz: G = 58 dB, τ = 20 ns. 400 MHz: G = 32 dB, τ = 16 ns | row-by-row fit, RMSE 1.4 / 1.8 dB; a pure exponential misfits by 3.7–3.9 dB. Screen contrast is user-adjustable in ViewPoint, so these are this survey's settings |

These are the defaults of the new `viewpoint` track (`processing/viewpoint.py`). The `analysis`
track keeps its amplitude-preserving SEC gain and 30 m background window, since detection
scores on it; it now also takes time zero from `ZERO LEVEL`.

## Match before and after

Mean over panels, `r_row` = row-by-row correlation with the screen (ignores gain),
`grey RMSE` = screen grey levels (0–255) after mapping our amplitudes to grey with the best contrast.

| Track | 800 MHz r_row | 800 MHz grey RMSE | 400 MHz r_row | 400 MHz grey RMSE |
|---|---|---|---|---|
| `display` (AGC, previous display output) | 0.55 | 31.3 | 0.40 | 45.0 |
| `analysis` (SEC, 30 m background) | 0.59 | 30.8 | 0.52 | 43.6 |
| `viewpoint`, centred 1.9 m background (Oct 2026) | 0.73 | 24.8 | 0.65 | 35.7 |
| `viewpoint`, trailing 1.0 m background (Dec 2026) | **0.82** | **20.1** | **0.88** | **20.8** |

The ceiling is limited by JPEG compression, black/white clipping on strong layers, and panels
whose marker circle covers the feature. Lines 58 (400 MHz) score lowest: most of the panel is
clipped by a strong metallic target.

## Confirmed in ViewR (ImpulseRadar's PC viewer)

ViewR 1.5.5 (.NET, shipped with ImpulseRadar's installers) implements the same radargram filters as
the ViewPoint field app (its filter panel lists DC, dewow, background removal, linear / exponential /
automatic gain and contrast, and it labels one dewow "ViewPoint"). What it does, and what we do:

| Item | ViewR | Ours | Result |
|---|---|---|---|
| Trace count | file size / (samples × bytes), not `LAST TRACE` | same | agrees |
| Depth | `sqrt((v (t + S/v) / 2)² − (S/2)²)`, t from the first arrival, v = `SOIL VELOCITY` (m/µs), S = `ANTENNA SEPARATION` | `sqrt((v t/2 + S/2)² − (S/2)²)` | same formula |
| Time zero | either header `ZERO LEVEL` or auto pick (default in ViewR): mean of 50 traces spread along the line, samples below 25 % of the peak zeroed, first local extremum | header `ZERO LEVEL` (the fit showed ViewPoint uses it) | on this survey the auto pick is 3–4 samples earlier at 800 MHz (≈2 cm deeper in ViewR) and within 1 sample at 400 MHz |
| Dewow | Gaussian, 41-sample window, σ = 8 samples (the header says `PREPROCESSING: Gaus, window: 41 width: 8`) | Gaussian, σ = one period | ours scores slightly better on the screenshots (0.82 vs 0.81 row r), so it is kept |
| Background removal | mean of the previous N traces (400 in ViewR's radargram; user slider in ViewPoint) | was a centred mean | **changed** to trailing, 1.0 m |
| Gain | manual: `((n·L·a) + e^(n·E·b))²` per sample from zero level, plus a contrast factor; automatic: 2500 / (mean \|amplitude\| over the next 4 periods), never below 1 | fitted curve `G (1 − e^(−t/τ))` | the automatic gain matches the screenshots worse than the fitted curve, so this survey used manual gain; kept |
| Migration | Stolt F-K, Hann taper, 0.11 m/ns in the 3D view | Stolt or Kirchhoff, off by default | display only |
| GPS source | `.gps` + `.time` matched by time stamp when both exist, else `.cor` | `.cor` | same for this survey (`.cor` only) |
| GPS cleaning | drops fixes with status 0, optional distance / angle filters, natural cubic spline through a point every 5 m (on by default), shift by the GPS prism offset, then linear interpolation per trace | linear interpolation per trace | **changed**: fixes with quality 0 are now dropped. The 5 m spline is not copied: ViewPoint's own KML uses the raw fixes |
| `.cor` / `.mrk` trace numbers | 1-based (trace N is the N-th trace in the file) | used as 0-based | one trace (≈1.9 cm) off; left as is, far below RTK-float accuracy |

Condor 1.6.68 (ImpulseRadar's 3D package for Raptor arrays) is protected by a licence envelope, so only
its manual was used (`docs/reference-manuals.md`).

## Reader and processing fixes found on the way

- `USER DISTANCE INTERVAL` was preferred over the measured step: distances were 7 % too long.
- `.cor` GPS of a dual-channel line is `<line>.cor`, shared by `_0` and `_1`; it was never found.
- `.mrk` markers (trace, sample, colour, position) are now read into `metadata["markers"]`.
- Empty `.iprb` files (two in this survey) now raise a clear error instead of a reshape error.
- The first trace of most lines is all zero; listed in `metadata["dead_traces"]`.
- Direct-wave picking used |amplitude|; on 400 MHz the positive and negative lobes are nearly
  equal and picks jumped about 7 samples trace to trace, which the per-trace alignment turned
  into vertical stripes. Picks now stay on one polarity (spread 7.0 → 1.8 samples, median line).

## Not the same data as the earlier screenshots

Earlier screenshots discussed in the project (555 traces, 0–145 ns, ~9.5 m, 0.135 m/ns) do not
come from this survey: here each line has 1100 samples, 0–107 ns (800 MHz) or 0–215 ns (400 MHz),
and ViewPoint used 0.1 m/ns. Those numbers still need their own raw files to check.

## Google Earth export (KML / KMZ)

ViewPoint's `Export/<project>.kml` (and the `.kmz` beside the data) is rebuilt from the raw files
alone, byte for byte, by `app/kml.py` (`tests/test_kml.py`, real-data test with `GPR_REAL_DATA`):

| Item | ViewPoint behaviour |
|---|---|
| Track | one green `LineString` per profile, vertices = the `.cor` GPS fixes as written, `lon,lat,0` |
| Markers | the `_0` channel's `.mrk`, one `Point` each, named `Mark: <line no.>.<k>`, at the `.mrk` position |
| Colour | `#<standard>:<index>` (APWA, AS5488, JUPEM), index = the `.mrk` status column (`APWA:2` = red) |
| Target depth | at the marker's sample with the bistatic depth above, **cut** to the centimetre (rounding puts 2 of 6 markers 1 cm deeper) |
| Status | the `.mrk` GPS quality (4 = RTK fixed) |
| Layout | all 25 styles always, CRLF lines, LF between coordinates, no newline after `</kml>` |

The export in this survey was written at 21:49, before lines 60–78 were measured and before the markers
on lines 3, 4, 5, 6 and 9 were added, so it holds 59 profiles and 6 markers; the raw folder now has
78 lines and 17 markers. The raw files are the reference, the KML a cross-check.

The app's **KMZ / KML** export writes the same file from the job, with our zones added in a separate
`GPR Analyzer zones` folder per profile (APWA pink, the program does not know what a utility carries),
and our own radargram snapshots in `AutoScreenShots/`. **นำเข้าเฉลย KML/KMZ** turns the markers of such a
file into reference picks on every channel of the same profile; a marker that is also in the line's
`.mrk` gets the `.mrk` trace, others the trace nearest its position.
