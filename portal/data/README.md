# Vendored data

- `vader_lexicon.txt`: the word list of VADER (Valence Aware Dictionary and sEntiment Reasoner),
  C.J. Hutto and Eric Gilbert, from https://github.com/cjhutto/vaderSentiment, unmodified. MIT
  licence: `VADER_LICENSE.txt`. `portal/semantics.py` reads column two (mean valence, -4 to 4) and
  scales it to -1..1. Only the file is used; none of VADER's code is.

## Valence table

`valence.tsv` is the combined word list for pos/neg emphasis. UTF-8, one lowercase word per
line, `word<TAB>valence<TAB>sources`, valence in -1..1. Lines starting with `#` are comments.
Neutral words are omitted. `|valence| >= 0.4` is the flag threshold used by `portal/semantics.py`.
`scripts/build_valence.py` writes the file; `scripts/valence_coverage.py` prints how much of the
captured-song vocabulary and of labMT's lyrics-rank vocabulary it covers.

VADER is the base: every alphabetic VADER entry is copied in, scaled by 1/4, except the everyday
senses in `_VALENCE_SKIP` (`like`, `please`, `well`, `yeah`, `play`, `miss`, and the rest of that
set), which are left out so they cannot be flagged. A word VADER does not already score at
`|v| >= 0.4` is added or raised only when the other sources agree it is clearly emotional.
AFINN, labMT, and Glasgow are each mapped onto VADER's scale by a straight-line fit on the
shared words (the coefficients are in the `#` header). Happiness scores are biased upward, so a
pleasant ordinary word (`song`, `baby`, `home`, `play`) does not get a positive flag from labMT
or Glasgow alone. `missing`, `missed`, and `misses` are not raised above their VADER values.

Sources, vendored unmodified under `valence_sources/` with their licence notices:

- `AFINN-en-165.txt` — Finn Årup Nielsen's AFINN-en-165. The repository
  https://github.com/fnielsen/afinn distributes it under Apache-2.0 (`AFINN-LICENSE.txt`,
  https://github.com/fnielsen/afinn/blob/master/LICENSE). The readme shipped with AFINN-111 in
  2011 said Open Database License 1.0 instead (https://opendatacommons.org/licenses/odbl/1.0/).
  The 2015 list has no separate ODbL notice. Both licences allow redistribution; the older
  copyleft is recorded because it is not certain the word list left it behind.
- `labMT-1.0.txt` — Dodds, Harris, Kloumann, Bliss, and Danforth, PLoS ONE 2011, Data Set S1.
  Creative Commons Attribution, as stated on the article
  (https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0026752): unrestricted use,
  distribution, and reproduction with credit. Notice: `labMT-LICENSE.txt`. This is the
  supplementary file, not the labMT-simple package (that README adds a non-commercial term).
- `glasgow-norms.csv` — Scott, Keitel, Becirspahic, Yao, and Sereno, Behavior Research Methods
  2019, supplementary valence column. CC BY 4.0
  (https://creativecommons.org/licenses/by/4.0/, PMC6538586). Notice: `glasgow-LICENSE.txt`.

## Theme tables

`portal/semantics.py` does not vendor the theme tables. `scripts/setup.sh` downloads the three
sources below and `scripts/build_semantics_data.py` writes `third_party/models/semantics/`
(int8 Numberbatch rows, a filtered ConceptNet adjacency, a WordNet synonym table, a lemma list,
and German/Korean-to-English synonym links). That directory is gitignored. The builder also
writes `NOTICE` there. `portal/data/title_aliases.tsv` is the only theme file in git: a small
hand list, currently with no entries, format `title_key<TAB>expansion terms<TAB># note`.

- ConceptNet Numberbatch 19.08 English — https://github.com/commonsense/conceptnet-numberbatch
  — CC BY-SA 4.0. The built matrix is a subset, quantised to int8 per row.
- ConceptNet 5.7 assertions — https://github.com/commonsense/conceptnet5 — CC BY-SA 4.0, with
  some constituent sources under CC BY 4.0. The adjacency, the FormOf lemma links and the
  cross-lingual synonym table are derived and are CC BY-SA 4.0 as well. Antonym edges are dropped.
- WordNet 3.0 (Princeton, via NLTK) — https://wordnet.princeton.edu/ — WordNet licence: use,
  copy, modify and distribute for any purpose without fee, keep the notice, and do not use the
  Princeton name in advertising. The synonym table and the exception list are derived from it.

Moby Thesaurus was not used. WordNet synsets are the thesaurus. No language model is called.
