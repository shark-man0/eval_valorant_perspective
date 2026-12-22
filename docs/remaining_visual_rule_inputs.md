# Remaining visual rule inputs

These optional development readers support investigation of MOV-01,
PEEK-01/02/04/05 and DEC-03/04. The probe itself adds no formally supported rules.
A separate, default-off [reviewed enemy presence option](reviewed_enemy_presence.md)
now connects individually reviewed original points for DEC-04.
Ally reading and TEAM-02/ADV-05/ADV-04 are outside this change.

| Rules | Input added or available | Evidence still needed before formal use |
| --- | --- | --- |
| DEC-04 | Registered minimap red proposals matched to pinned official portraits | Formal use is limited to individually reviewed original points admitted by the separate option; other points remain candidates |
| DEC-03 | Literal negative HUD badges read by two fixed Japanese OCR models; optional external-font word shapes | Positive-episode quality, acceptable precision/abstention, native ownership and temporal support |
| MOV-01 | Native magazine/reserve observations, optional current TRAIN templates, conservative magazine-drop intervals | Native weapon identity, validated movement at the shot interval, native own-view admission |
| PEEK-01/02/05 | Every native frame can be retained for world-view review | A qualified cover-exit/reveal detector; movement followed by firing alone is insufficient |
| PEEK-04 | Native world-view evidence can be retained | Observed firing-direction exposure; minimap branches or 2D floor rays are not three proven firing directions |

The readers do not change triggers, required predicates or scoring policies.
The existing unqualified movement/peek heuristic remains disabled.

## Readers

`EnemyPortraitReader` verifies map registration on each ROI, then requires the
same local centre to satisfy red-ring geometry and official-portrait similarity.
The complete portrait core must lie inside the registered floor. Its Agent UUID
is a candidate identity, not independently verified identity. A missing detection
never establishes an empty minimap, an exhaustive enemy count, or `enemy_lost`.

`LiteralStatusBadgeReader` detects a red HUD rectangle and reads the word after
its icon. Two distinct, pinned Japanese Tesseract models must return exactly the
same allowed negative-status label. Raw OCR scores remain measurements, not
probabilities. Brightness, a dark minimap, and an unrelated red rectangle cannot
create a status Fact. Ownership and duration remain unknown.

`NativeAmmoReader` uses a pinned external English model on grayscale and bright
mask views of the magazine and reserve windows. Disagreement is unknown.
`magazine_drop_intervals` requires two stable readings before and three after a
drop, every native frame present, the same source/timebase/Round/weapon/reserve,
and observed own-live state throughout. The output bounds the HUD change between
two PTS ticks; it does not assert the physical shot instant or movement at it.

`SyntheticStatusBadgeReader` uses an explicitly supplied, hash-bound external-font
bank. Negative words compete against unrelated or beneficial HUD words. The
negative family may be a candidate while the exact word remains unknown (for
example, ambiguous `衰弱`/`脆弱`). A family candidate still has unknown affected
side and duration. Thresholds and glyph scores are not calibrated probabilities.
The optional Qt builder renders direct font glyphs without fallback; recording
pixels are not accepted by that builder.

`NativeTemplateAmmoReader` reads magazine and reserve independently with a private
recording-derived model. Before decoding its arrays, it requires a registered model
receipt, an exact manifest hash and ancestry, and current DEVELOPMENT/TRAIN sources.
Legacy models containing sources that have since become protected are refused.
`build_ammo_templates.py --reviewed-labels` can consume provisional, hash-bound TRAIN
crop annotations; explicit UNKNOWN regions are excluded instead of becoming zero.
All ten digits in each field still require at least five fitted glyphs. Repeated
frames from an episode are training samples, not independent quality observations.

Fixed assets, font banks, private TRAIN templates and external OCR models must be
supplied explicitly. Each optional reader returns a separate output; simultaneous
outputs are not automatically combined into agreement. Tesseract is an
optional command-line development dependency, not a new application dependency.

## Bounded native probe

The existing probe still defaults to 0.2-second native points and no optional
readers. `--dense-native` retains every original native frame in its bounded
one- or two-second window. Both original integer-second endpoint pixels must
reproduce the canonical index. Fractional frames remain a new acquisition.

```sh
PYTHONPATH=src:. python scripts/rules/probe_native_rule_inputs.py \
  --catalog PRIVATE/catalog --recording DEVELOPMENT_ID \
  --index PRIVATE/index.json --start 100 --seconds 2 \
  --output PRIVATE/new-native-review --dense-native \
  --enemy-assets PRIVATE/verified-official-assets \
  --enemy-report PRIVATE/canonical-report.json --enemy-atlas PRIVATE/atlas.png \
  --tesseract /path/to/tesseract \
  --status-fast PRIVATE/fast-jpn --status-best PRIVATE/best-jpn \
  --ammo-model PRIVATE/eng
```

Enemy assets/report/atlas must be supplied together and bind to the probe's
source SHA, timeline SHA and atlas SHA. Status models must differ. Executable
and model contents are pinned and checked during reading. The report records
implementation hashes and optional-reader input fingerprints. Partial optional
arguments, changed inputs and pixel mismatches fail closed.

To use the new readers, add `--status-shapes PRIVATE/font-bank` and/or
`--ammo-templates PRIVATE/TRAIN-cache`. Both default to off and need no Tesseract
at runtime. Building the font bank requires the existing optional GUI dependencies;
building the TRAIN bank requires the development-time OCR tool. See
[remaining six input checks](remaining6_input_checks.md) for current evidence.

Protected catalog splits are refused before the index is opened. Native images,
PTS, labels and reports must stay in a new private directory outside Git. All
outputs retain `formal_outputs: 0`; per-frame native Camera qualification remains
explicitly unverified. Bracketing SELF/ALIVE/ACTIVE seconds alone do not qualify
every fractional frame.

## Development evidence, 2026-12-12

The fixed enemy reader was checked on 184 fresh native images from 13 development
recordings outside its prior 12-source tuning/check pool. Positive/control cases
were mixed before AI visual labels were pinned. The model-enriched cohort covers
92 Rounds; it is not a random population recall study or independent certification.

The original pinned annotations produced 84 correct proposals, 7 incorrect,
18 missed labelled portraits and 4 proposals in ambiguous regions. The Wilson
95% precision lower bound is 0.8496. Fully resolved positive frames were all-correct
in 83/89 cases (lower bound 0.8606). Both miss the 0.90 development target. Agent
identity was not labelled. These results do not authorize enemy Facts.

All 184 are valid fresh native acquisitions, but none reproduced the old canonical
index's complete frame pixels. That distinction is retained: recognition review
on fresh pixels does not repair shared-state evidence bound to old pixels.

A separate status scan covered 3,075 native timestamps across 13 development
recordings and found 69 red-geometry candidates. Geometry alone often selected
world objects or other HUD words. The first ten recordings supplied development
examples, including the literal word `行動妨害`; the final three were kept for a
separate check. Its seven selected review cases contained two readable `衰弱`
examples. Neither passed two-model agreement, and no positive was emitted.
There is therefore no demonstrated positive precision on that check, and the
reader must remain a candidate supplier. Two nearby frames are not two independent
status episodes.

AI labels throughout are provisional, not human GT. Failed checks and original
annotations are retained privately. No holdout/qualification footage, private
media, labels, native timestamps or recording identities are published here.
