# Adding a new dataset

This guide explains how to add a new dataset (or new data for an existing one) to the
genetics results platform, for one or both deployment profiles (`finngen` and `daly`).
It is written for both humans and LLM agents. Follow it top to bottom; the checklist at
the end is the short version.

> Golden rule: a dataset is only "done" when it is consistent across **all** of these
> layers — otherwise the API serves it but the agent can't describe it, or BigQuery
> mislabels its `resource`, or one profile works and the other doesn't.

## 1. Mental model: two config layers

There are two distinct configuration layers. Knowing which one a change belongs to is
the single most important thing.

| Layer | Lives in | Holds | Delivered to runtime by |
|-------|----------|-------|--------------------------|
| **Canonical `datasets.yaml`** | `genetics-results-suite/configs/datasets.yaml` | Profile-independent `resources`, BQ `tables` metadata, `dataset_to_resource_rules`, the sandbox's `gene_sets.release` pin; the per-profile `gene_set_licences` allowlist; and the per-profile **dataset registry** (`profiles.<profile>.datasets`) — descriptions, versions, sample sizes, `pseudo_credible_sets`, etc. | `deploy.sh` creates the `datasets-config` ConfigMap from it and mounts it into the **results-api** and **db-api** pods at `/app/configs/datasets.yaml`. No image rebuild needed. |
| **results-api product configs** | `genetics-results-api/app/config/profiles/<profile>/*.py` | The **actual GCS file paths** (`credible_sets.py`, `summary_stats.py`, `exome_results.py`, `gene_based_results.py`, `expression.py`, `coloc.py`, …) ; the exact-dataset-name → `(resource, version)` map (`dataset_to_resource`) is derived from the registry entries' `dataset` field. | Baked into the **results-api Docker image at build time** (`build.sh` clones the repo from GitHub). Changes require **rebuild + rollout** of results-api, and must be committed/pushed first. |

Consequences:

- Adding **metadata** about a dataset (description, version label, pseudo flag, sample
  sizes, a new resource label) → edit `datasets.yaml`, then `sync-datasets.sh`. It reaches
  the pods on the next `deploy.sh` via the ConfigMap.
- Adding/changing **where the data actually lives** (GCS paths) or how a `dataset` column
  value maps to a resource for range queries → edit `genetics-results-api`, then rebuild
  and roll out the results-api image.
- Most new datasets touch **both** layers.

## 2. Repos involved

- **genetics-results-suite** (this repo) — canonical `datasets.yaml`, deploy/build/sync
  scripts, docs. Source of truth for metadata.
- **genetics-results-api** — serves results from GCS files over HTTP. The agent's MCP
  credible-set / summary-stat / exome tools all call this API, so this is what makes a
  dataset **searchable and agent-reachable** for those tools. Holds the GCS paths.
- **genetics-results-db** — db-api (BigQuery proxy for the agent's `query_database` /
  schema tools) and the BQ view SQL (`schemas/*.sql`). Reads `datasets.yaml` at runtime
  for resource/table metadata; the `*_v` views map the `dataset` column → `resource`.
- **genetics-mcp-server** — the agent/backend and standalone MCP server. Has **no
  hardcoded dataset paths**; it reaches everything through results-api and db-api, so it
  usually needs **no changes**.
- **genetics-results-browser** — the web frontend. Discovers resources/datasets from
  db-api `/schema` (see `src/features/chat/schemaApi.ts`), so a new dataset surfaces
  **automatically with no code change**. The one exception is display naming: if the raw
  `dataset` id reads poorly or ambiguously in the result tables, add a frontend label
  override to `DATASET_LABEL_OVERRIDES` in `src/features/table/utils/tableutil.tsx`
  (e.g. `UKB_PPP` → "UKBB PPP (Olink 3K)"). Optional, and only for display clarity.

Both `genetics-results-api` and `genetics-results-db` read `configs/datasets.yaml` from
their own checkout when run locally, but that file is **gitignored and untracked** in
both repos (`genetics-results-api/.gitignore`, `genetics-results-db/.gitignore`) — it
exists only as a local copy, placed there by `scripts/sync-datasets.sh` (and by
`deploy.sh`, best-effort). It is a local-dev convenience so a developer's sibling
checkout is not stale; it is never committed and never part of an image. The
deploy-time ConfigMap is authoritative at runtime.

## 3. First decide: new resource, or new data for an existing resource?

A **resource** is a data source (e.g. `finngen`, `pgc`, `ibd_gwas`). A **dataset** is a
specific product within a resource (e.g. `pgc_scz`, `pgc_bip` both live under resource
`pgc`). Multiple datasets can share a resource.

- If the data belongs to a **source already present** (e.g. another FinnGen release, or —
  as in the IBD pseudo-CS example below — credible sets for a GWAS whose summary stats are
  already served), **reuse the existing resource and ideally the existing dataset id**.
  Do not invent a parallel resource. Check `resources:` and the `profiles.*.datasets`
  registry in `datasets.yaml` first.
- If it is a genuinely new source, add a new `resources:` entry (shared, profile-independent)
  with a `label`, `description`, and `aliases` so the agent can map user phrasing to the
  resource filter.

Keep related datasets tidy: if summary stats, credible sets, and exome results all come
from the same study, they should share one resource and consistent dataset ids/phenotype
codes across the product configs.

## 4. Add the dataset metadata (`datasets.yaml`)

In `genetics-results-suite/configs/datasets.yaml`:

1. **(If new source)** add a `resources.<resource_id>` block.
2. Under **each profile you target** (`profiles.finngen.datasets` and/or
   `profiles.daly.datasets`), add a `<dataset_id>:` entry. The two profiles share
   identical definitions **except** the pair `metadata_file` / `metadata_harmonizer`,
   whose GCS paths differ by bucket and whose harmonizer is null wherever the file is:
   - finngen: `gs://finngen-commons/results_api_data/...`
   - daly: `gs://daly-genetics-results/...`
   A profile whose bucket the metadata has not been staged into keeps `metadata_file`
   (and `metadata_harmonizer`) `null`, with a comment saying why: `build_phenotypes.py`
   opens every non-null `metadata_file` before it looks at the harmonizer, so a path that
   does not exist yet fails `load_phenotypes.sh` for that whole profile. The cost of the
   null is that the dataset's trait codes stay unresolved in `phenotypes_v` there, unless
   the entry also lists its phenotypes inline: the builder falls back to that list.
   Required fields: `resource`, `version`, `description`, `author`, `publication_date`,
   `data_type`, `trait_type`. Optional: `n_samples`/`n_cases`/`n_controls`/`n_phenotypes`,
   `phenotypes:` (for small fixed-phenotype sets), `metadata_file`, `metadata_harmonizer`,
   `pseudo_credible_sets: true` (if credible sets are pseudo, not formally fine-mapped;
   the browser's gene page reads this flag and `trait_type` through the bff's
   `/api/v1/gene_association` route to label and filter a GWAS dataset's credible sets),
   `cohorts: [token, ...]` (the sample collections that contributed, for the MR sample-overlap
   statement; leave it out when the entry does not state its provenance, and do not read a
   missing token as evidence that a cohort is absent — see `docs/datasets-yaml-schema.md`,
   "Field details for `cohorts`"),
   `collection: true` + `subdataset_id_field` (for large sub-study collections),
   `substudy_metadata: true` (a metadata file of sub-studies that feeds only the dataset's
   sample-size stats).
   See `docs/datasets-yaml-schema.md` for the full field reference and enums.
3. **(If the data goes into BigQuery)** add a `dataset_to_resource_rules` entry mapping the
   BQ `dataset` column value to the resource, unless the default `* → LOWER(dataset)`
   fallback already produces the correct resource id. It does **not** when the column value
   lowercased differs from the resource id (e.g. `IIBDGC` → would give `iibdgc`, but the
   resource is `ibd_gwas`, so an explicit rule is required). Put more specific patterns
   before broader ones; the `*` fallback stays last. A rule the fallback would have got
   right anyway is still worth adding (`BRaVa` → `brava`): `scripts/monitor/bq_summary.py`
   builds the resources it expects in each view from the rules that carry `applies_to`
   (`_get_config_expected`), so a dataset the fallback resolves silently is monitored by
   nothing.

Then propagate to the sibling repos:

```bash
./scripts/sync-datasets.sh                 # their main checkouts
./scripts/sync-datasets.sh --tree worktree # their worktrees of this tree's name
```

Run it from the tree whose branch the edit belongs to — the source is always the invoking
script's own tree. `scripts/dev-stack.sh up` runs the sync for the tree it starts, so a
local stack picks the change up on the next `up` either way.

## 5. Add the data paths (`genetics-results-api`)

Edit the product config(s) under `app/config/profiles/<profile>/` for **each profile**.
Each entry's `id` is what `dataset_products()` keys on, so a matching `id` is what makes
the `/datasets` endpoint advertise the product (this is how the **agent and search find
it**). `dataset_id` links the entry back to the `datasets.yaml` registry; `resource` is
the API-side resource grouping.

- **Summary statistics** → `summary_stats.py`, `summary_stats_data_files` list. One entry
  per phenotype with `"file"`, `"phenotype"`, and a `"column_mapping"`.
- **Credible sets** → `credible_sets.py`, `data_files` list. A `"cs"` block with a
  `"prefix"` (per-phenotype individual files), a `"suffix_95"`, and an `"all_cs_file"`
  (combined tabix-indexed file used for gene/region/variant range queries). QTL datasets
  may also set `"all_cs_qtl_file"`; FinnGen-style sets add a `"stats_file"`.
- **Exome variant results** → `exome_results.py`, `exome_data_files`. An `"exome"` block
  with either an `"all_exome_file"` (combined) and/or a `"prefix"` + `"suffix"` for
  per-phenotype files. The by-gene, by-region and by-variant routes read only the combined
  file, so a resource without one is reachable by phenotype alone.
- **Gene-based / burden results** → `gene_based_results.py`, `gene_based_data_files`. A
  `"gene_based"` block with a `"file"` (combined, gene-locus indexed, backs
  `/gene_based/{gene}` across all traits) plus a `"prefix"` + `"suffix"` for the
  unfiltered per-trait files that `/gene_based_results_by_phenotype/{resource}/{trait}`
  streams. The per-trait files are also what BigQuery's `gene_burden_results` is loaded
  from. For genebass the combined file holds the mlog10p_burden > 4 hits only. The files
  have no `resource` column; `/gene_based/{gene}` appends one from the data file's
  `"resource"`, so a new entry's `"resource"` is what the SDK's `gene_burden(gene=...)`
  frame shows. A per-trait file is named by its rows' `trait_original`, and that string is
  the phenotype code the registry advertises (inline `phenotype_code` or the metadata
  file's phenocode), because `/gene_based_results_by_phenotype` resolves a code to
  `prefix`+code+`suffix` and nothing translates. results-api's startup check HEADs every
  inline code's file; a munge that writes another spelling fails startup rather than
  serving 404s (`genetics-results-munge/scripts/relabel_traits.py` rewrites an existing
  file's trait columns when the raw inputs are gone).
- **Expression / coloc / chromatin** → the correspondingly named module.
  A coloc entry whose pairs have a gene QTL side (eQTL, pQTL, sQTL) can also set
  `"coloc_gene_file"` and `"gene_gencode_version"`: the copy of its pair file indexed on the
  QTL gene, which is what `/colocalization_by_gene/{gene}` reads to return a gene's cis and
  trans colocalizations (`genetics-results-munge/scripts/coloc/create_gene_indexed_coloc_file.sh`).
- **Gene-disease** → `gene_disease.py`. Not a list of products but one block per source,
  each with a `"file"` and a `"columns"` map from the endpoint's `output_columns` to that
  source's own column names; a source that omits an output column serves `NA` for it.
  Monarch additionally declares `uuid_from`, the columns its synthesised row id is composed
  from. See section 13 for what a refresh of these involves.
- **Gene constraint** → `gene_constraint.py`. One plain TSV per profile (`file`), or `None`
  where the profile does not serve it, which also leaves `/gene_constraint/{gene}`
  unregistered there. The shared `app/config/gene_constraint.py` declares the columns and the
  type each is served as; the file must carry exactly those, as
  `genetics-results-munge/scripts/munge_gene_constraint.py` writes them. A new gnomAD release
  is a new file name beside the old one and a one-line profile edit, as for gene-disease
  (section 13), plus `version` and `publication_date` on the `gnomad_constraint` registry
  entry of each profile that serves it.
- **Trait name embeddings** → `trait_embeddings.py`. Not a dataset to add but an index over
  all of them: one vector per distinct trait name `/resource_metadata` serves, built by
  `genetics-results-munge/scripts/build_trait_embeddings.{py,sh}` and read by `/trait_search`
  and `/trait_similarity`. The profile names a release *pointer* (`release_pointer`, or
  `TRAIT_EMBEDDINGS_RELEASE_POINTER`), not a file, in the manner of section 20: the daly
  profile names `gs://daly-genetics-results/trait_embeddings/releases/CURRENT`, the finngen
  profile `None`, which leaves both routes unregistered. **Adding a dataset with phenotype
  metadata, or changing trait names, makes the index stale**: the new traits are simply absent
  from `/trait_search` until it is rebuilt against an API that serves them
  (`API_BASE=... scripts/build_trait_embeddings.sh --stage`, see the munge repo's
  `docs/trait-embeddings.md`). The rebuild embeds only names the current release lacks, and
  results-api switches to the new release at its next pointer refresh, without a deploy.
  `/trait_similarity` is unaffected by staleness, since it embeds what it is given.
- **Open chromatin / variant effect** — unlike a plain new dataset (which only needs a
  `datasets.yaml` entry plus an existing product config), these are two **new products**.
  Each gets its own new results-api tabix vertical (`open_chromatin.py` / `variant_effect.py`,
  cloned from the chromatin_peaks vertical) plus a new BigQuery view (`open_chromatin_v` /
  `variant_effect_v`) — position-indexed and variant-indexed respectively, `data_type:
  open_chromatin` / `variant_effect` and both `trait_type: null`. Those modules/views are
  created by the sibling results-api and results-db tasks in this epic; this repo only adds
  the `datasets.yaml` registry entries and any `dataset_to_resource_rules`.
- **MPRA** (`siraj_mpra`, Siraj et al. 2026) reused this same new-vertical + new-view pattern:
  a measured MPRA functional annotation with its own results-api tabix vertical (`mpra.py`) and
  BigQuery view (`mpra_v`, variant-indexed, LONG one row per variant × cell line), `data_type:
  mpra` and `trait_type: null`. As above, this repo only owns the `datasets.yaml` entries and
  `dataset_to_resource_rules`.
- **Rare-CNV dosage sensitivity** (`rcnv`, Collins et al. 2022) is the other shape: a
  BigQuery-only product with **no** results-api vertical and therefore no product config
  entry at all. This repo owns the `datasets.yaml` resource, dataset and `tables` blocks;
  the views are built in genetics-results-db and reached through BigQuery only — the
  `get_dosage_sensitivity` / `get_rcnv_associations` MCP tools, `query_database` and the
  sandbox. **A registry entry with no product config is still an entry**: results-api's
  `/api/v1/datasets` catalogue iterates the registry rather than the product configs, so the
  dataset is listed there with no products against it. That is the intended shape, not an
  oversight — it is how an agent that only reads the catalogue still learns the data exists.
  Its `metadata_file` payload, `configs/rcnv_pheno.json`, is **derived, not hand-typed**:
  the paper's meta-analysis drops any cohort contributing fewer than 300 cases to a
  phenotype, so Table S2's `Total` counts cases from cohorts the phenotype never used and
  the pooled control sample (491,952) overstates controls by up to 7x. `num_cases` sums
  the S2 cohort columns with >=300 cases and `num_controls` sums the S2 control row (`-`)
  over those same cohorts -- HP:0000118 keeps all 7 cohorts (458,326 / 491,952),
  HP:0012759 drops cohort 5 (132 cases), HP:0004323 keeps 3 cohorts and 70,024 controls.
  Re-run it over the supplement's Table S2 as `table_S2.tsv` (columns HPO, Description,
  Total, Cohort 1..7):

  ```sh
  awk -F'\t' 'NR==1{next} $1=="-"{for(i=4;i<=10;i++)k[i]=$i+0;next} {c=0;t=0;for(i=4;i<=10;i++)if($i+0>=300){c+=$i;t+=k[i]} gsub(/:/,"",$1); print $1"\t"$2"\t"c"\t"t}' table_S2.tsv \
    | python3 -c 'import csv,json,sys; json.dump([{"phenocode":r[0],"phenostring":r[1],"num_cases":int(r[2]),"num_controls":int(r[3])} for r in csv.reader(sys.stdin,delimiter="\t")], open("configs/rcnv_pheno.json","w"), indent=4)'
  ```

### The shared-combined-file + per-row resource filter (important for credible sets)

Several datasets can share one combined file (e.g. the external pseudo-CS live in one
`ext_pseudo/EXT_*_pseudo_credible_sets.*.tsv.gz`). For range/variant queries the results-api
tabixes each unique `all_cs_file` once and then **filters rows by resource**. The per-row
resource is computed from the row's `dataset` column via `dataset_to_resource`
(`app/config/datasets.py`), which is built from the `dataset` field of every registry entry
in the active profile. **If a shared-file `dataset` value has no registry entry carrying it,
it resolves to `unknown` and the rows are silently dropped from gene/region/variant queries**
(per-phenotype lookups via the individual `prefix` files still work). So when adding a
dataset whose rows live in a shared combined file, set `dataset` on its registry entry in
**both** profiles, e.g. `dataset: IIBDGC` under `ibd_gwas`.

After editing, sanity-check the import for both profiles:

```bash
cd ../genetics-results-api
for p in finngen daly; do CONFIG_PROFILE=$p python3 -c "
from app.services import config_util
print('$p', config_util.dataset_products('<dataset_id>'))"; done
```

### Consequence stamping for credible sets that are not FinnGen data

The munge of a non-FinnGen credible-set resource (eQTL Catalogue, Open Targets, NMR,
PGC SCZ fine-mapping, UKB-PPP) writes `most_severe` and `gene_most_severe` as `NA`. The
consequence is stamped afterwards, from the gnomAD consequence file that
`genetics-results-munge/scripts/build_gnomad_annotation.py` cuts out of the served gnomAD
sites file, by `genetics-results-munge/scripts/annotate_resource.sh`: one run per resource,
every object under the served prefix (combined file, gene-indexed QTL copy, per-trait
files), stats regenerated from the stamped rows, written under a **new** prefix because the
results-api treats a served path as immutable. Point the profile at the new prefix in both
profiles and reload `credible_sets` from it. FinnGen-cohort resources and the pseudo credible
sets keep the FinnGen annotation their munge joins; `credible_sets_v`'s `most_severe`
description in `configs/datasets.yaml` says which resources carry which.

### LD panels are not datasets

An LD panel served by `GET /ld/{variant}` has no entry in `datasets.yaml`, no BigQuery view and
no `resource`: it is a per-profile list in genetics-results-api
`app/config/profiles/<profile>/ld.py`. One entry names the panel, a `file_template` with a
`{chrom}` placeholder, the chromosome labels the files exist for, the statistics the files
carry after `chr pos variant1 variant2` (`fields`, a subset of `r`, `r2`, `d_prime` that must
include `r2`), and the `r2_floor` and `max_distance` the matrices were computed with. The files
are long-format pair lists, both orderings present, bgzipped and tabix-indexed on the first
variant's position (`tabix -s1 -b2 -e2`); `gs://daly-genetics-results/ld/finngen/r12/README`
records how the first one was made. Startup verifies every file an entry names and holds it to
the exact header the entry declares, so stage the files (and their `.tbi`) before adding the
entry, and add it to one profile at a time as its bucket gets them. `GET /ld/panels` shows what
a deployment serves. The suite's `docs/project-spec.md` ("LD: own panels and the upstream
proxy") describes the route family.

## 6. BigQuery views (`genetics-results-db`)

Only relevant if the data is loaded into BigQuery (for the agent's raw `query_database`
and schema tools). The `*_v` views derive the `resource` column from the `dataset` column
via the same `dataset_to_resource_rules` in `datasets.yaml`.

After changing the rules, regenerate and verify the view SQL:

```bash
cd ../genetics-results-db
python3 scripts/generate_resource_sql.py generate credible_sets_v   # prints the CASE fragment
python3 scripts/generate_resource_sql.py lint                       # must report "All views match."
```

If `lint` reports a mismatch, edit the affected `schemas/*_v.sql` so the `CASE` block matches
the generated fragment. **What `lint` covers is not a list in the script**: it is every view
whose `tables.<view>.resource_derivation.mode` in this file is `view_case` (a generated `CASE`
in the view SQL) or `load_time` (the same `CASE` applied by the loader and stored on the base
table, so lint asserts the SQL has none). A view opts out with `mode: none` and a `reason`
recorded beside it — so the question a new view raises, dataset-discriminated vs
registry-authoritative vs single-source constant, is answered in `configs/datasets.yaml` and
nowhere else, and a view added without an answer fails loudly.

The monitor (`scripts/monitor/views.py`) checks per-resource coverage of every view some
`dataset_to_resource_rules` entry names in `applies_to`: a view no rule covers takes its
`resource` from the registry, a constant or a base table it regroups, and has no expected set
to compare against. Adding a
rule with a new view in `applies_to` therefore adds that view to the daily BigQuery check.
Re-derive the modes rather than trusting this paragraph — from this repo's root:

```bash
python3 -c "import yaml;t=yaml.safe_load(open('configs/datasets.yaml'))['tables'];print('\n'.join(f\"{i['resource_derivation']['mode']:<10} {n}\" for n,i in t.items()))"
```

Apply the schema/view changes to BigQuery with `scripts/setup_bigquery.sh` (creates tables
`IF NOT EXISTS` and re-applies every `*_v` view via `CREATE OR REPLACE` — no data loss;
`--recreate` drops and rebuilds tables and **deletes data**). To apply just one changed
view, pipe its `schemas/<view>.sql` through `bq query` after substituting the
`genetics_results` placeholder with `<project>.<dataset>`.

**There is no dev deployment and no dev BigQuery dataset for either production brand —
`phewas-development` is production, and so is the daly `finngenie` cluster; the third
*deployment*, `daly-staging` (cluster `finngenie-staging`), rehearses manifests but shares
daly production's `genetics_results` (`docs/environments.md`, private internal repo;
`genetics-results-suite-zaw`).** Anything
beyond an additive `CREATE OR REPLACE VIEW` (a rename, a re-clustering, a `DROP`) should
be rehearsed first in the throwaway dataset that
`scripts/bq-dev-dataset.sh` builds; `setup_bigquery.sh` already takes `PROJECT_ID` /
`DATASET_ID` / `LOCATION` from the environment, so pointing it at the rehearsal dataset
needs no file edits. See **`docs/bigquery-dev-dataset.md`** (private internal repo).

These counts rot easily, so re-derive them rather than trusting this paragraph — and note
that `phewas-development` is **not reachable from the admin instance** (no kubeconfig
context; `gcloud container clusters list --project phewas-development` returns 403), so
the numbers below cannot be re-derived from this checkout at all. As of 2026-08-13,
`bq ls phewas-development:genetics_results` held **18 base tables and 15 views** — a
measurement of a system this checkout cannot reach, so it is not re-derivable here and has
not tracked the views added since. What *is* derivable is the registry: `tables:` in
`configs/datasets.yaml` has an entry per documented view, and the subset whose `resource`
is computed by a `CASE` in the *view SQL itself* is exactly `resource_derivation.mode ==
'view_case'` (the first command above prints the mode of every view; `credible_sets_v` is
`load_time` — its `CASE` runs once in the loader and is stored on the base table, not in
the view — so `mode != none` overcounts this subset by one). The views outside the
`view_case` subset that still carry a `resource` column as a hardcoded single-source
constant — `gene_annotations_v`, `dosage_sensitivity_v`, `variant_annotation_v`,
`gnomad_variant_annotation_v`, `gnomad_mpc_v`, `gnomad_missense_constraint_regions_v`,
`phenotypes_v`, `datasets_v` — are `resource_derivation.mode == 'none'` with
`resource` in `columns:`, except `decode_pqtl_signals_v`, which is `none` because it passes
through the `resource` credible_sets stored at load time rather than holding a constant;
re-derive the list from the yaml rather than trusting a hand-written one, since it has
already gone stale once.

### Column types (`tables.<view>.column_types`)

Every column documented in a view's `columns:` block must also appear in its
`column_types:` block, with the column's BigQuery type. The sandbox schema docs
(`sandbox/schema/<view>.md`, generated into the code-execution image) are the only
description of these views a sandboxed agent gets, and without the type it writes SQL that
cannot run — `chr` is `INT64`, so `chr = 'chr5'` and `chr = '5'` are both errors, and
`gene_annotations_v.gene_group_ids` is `ARRAY<INT64>`, so it needs `UNNEST`.

**Do not type them by hand.** Once the view exists (or has been re-applied after a column
change), read the types back out of BigQuery:

```bash
bq query --project_id=<project> --use_legacy_sql=false --format=csv \
  'SELECT table_name, ordinal_position, column_name, data_type
   FROM genetics_results.INFORMATION_SCHEMA.COLUMNS
   WHERE table_name = "<view>"
   ORDER BY ordinal_position'
```

Copy `data_type` verbatim — that is the spelling BigQuery uses, `ARRAY<...>` and
`STRUCT<...>` included.

The `genetics_results.` prefix in that query is **not** a counter-example to the rule for
`examples:` sql, and the difference matters when adding a view. The query above is run by a
maintainer with `bq` straight against BigQuery, which has no default dataset, so it must
name one. Anything under `examples:` goes through db-api instead and must name views
**bare** — `FROM <view>`, no prefix, no backticks — because db-api qualifies them with its
own `DATASET_ID` (`genetics-results-suite-bee`; see `docs/datasets-yaml-schema.md`,
"Field details for `tables.<table>.examples`"). Then regenerate and check:

```bash
python3 scripts/gen-sandbox-docs.py       # refuses if any documented column has no type
python3 scripts/test-sandbox-docs.py      # gates scripts/build.sh
scripts/check-example-scans.py --project daly-finngenie --dataset genetics_results --profile daly
```

The third command is the one the offline harness cannot replace: it dry-runs every example on
live BigQuery against the sandbox's per-query scan cap (`deploy.sh` runs it again before the
first `kubectl apply`). BigQuery checks that cap against its partition-pruned estimate, so on
a large view an example needs a literal predicate on the view's `partition_column` (`chr`
on the association views) however few rows its other filters match — an equality on a
clustering key or on the derived `resource` column lowers the bytes billed, not the
estimate. Declare a new view's `partition_column` and `clustering_columns` from the
`PARTITION BY` / `CLUSTER BY` in genetics-results-db's `schemas/<table>.sql`; the same
script holds the declaration to the live table.

If the view's data is loaded on some deployments only, add `profiles: [<profile>, ...]` to
its `tables:` entry (see `docs/datasets-yaml-schema.md`). The view then appears in
`_availability.json` after regenerating, and `scripts/test-sandbox-docs.py` checks that no
schema file or stub a profile outside the list is shown still names it, or its base-table
stem, in any case. Another view's prose or an SDK function that mentions a gated view fails
that check, so word it without the name or gate it the same way. On a deployment whose
`config_profile` is not listed, db-api refuses the view, the mcp-server prompt omits it, the
sandbox image is built without its doc, and `check-example-scans.py` skips its examples.

The harness fails on a missing entry, on a stale entry naming a column that no longer
exists, and on anything that is not a BigQuery type spelling (`INT`, `float`, a pasted
description). It does **not** compare the recorded type against live BigQuery — it runs on
a build host with no credentials — so re-running the query above after a view change is the
step that keeps them true. See `docs/datasets-yaml-schema.md` for the field reference.

Loading the actual rows into the base tables is a separate step — **not** done by
`deploy.sh`. The low-level loader is `scripts/load_data.py`; per-data-type wrapper scripts
drive it (e.g. `load_pseudo.sh` for the shared external/meta pseudo credible-set bundle,
`load_credsets_coloc.sh`, `load_genebass_variants.sh`, `load_gene_burden_extra.sh`, …). Each
wrapper deletes the dataset's existing rows and re-appends from GCS, so adding a new
`dataset` value (e.g. `IIBDGC`) means adding it to the relevant wrapper's GCS file list and
its delete-before-load set. Set `PROJECT_ID`/`DATASET_ID`/`GCS_BUCKET`/`GCS_PREFIX` per
profile (finngen vs daly buckets).

### Metadata tables (`phenotypes`, `datasets`)

Both are derived entirely from this file plus the `metadata_file` JSON/TSVs it points at, and
are rebuilt in full by `genetics-results-db`'s `scripts/load_phenotypes.sh` (which calls
`scripts/build_phenotypes.py`). **Re-run it after any change to a dataset entry, a resource
entry or a metadata file** — nothing else propagates registry edits into BigQuery.

The link from a registry key (`finngen_gwas`) to the `dataset` value the results tables
actually carry (`FinnGen_R14`) is the entry's own `dataset` field. That value is baked into
the source TSVs by `genetics-results-munge`, so the registry records it rather than deriving
it, and **a new dataset needs the field** or it gets a `datasets` row with `dataset = NULL`
and no `phenotypes` rows. The relation is many-to-many in both directions (`pgc_scz` +
`pgc_bip` both ship inside `PGC`; `finngen_pqtl` is `FinnGen_Olink` in `credible_sets` but
`FinnGen_Olink_3K` in `colocalization`, so its field is a list), which is why neither
`resource` nor the registry key can serve as the join key. The same field is what
results-api's `dataset_to_resource` and the `dataset` key of `/v1/datasets` are built from,
so it is set once. The loader cross-checks it against the live views in every direction and
**fails the build** on any mismatch.

A dataset that is registered but **not loaded in one deployment** is declared in
`build_phenotypes.ABSENT_FROM_RESULTS`, which suppresses its rows there. Entries are scoped to
the profiles they apply to: the fact recorded is deployment state, not a property of the
dataset, and a globally-listed name silently drops the rows in a deployment that *does* hold
the data. Scope a new entry to the profile you measured, not to all of them.

The **scope** of that cross-check is derived from the views marked `exposed: true` in
`datasets.yaml` (by `genetics-results-db`'s `scripts/live_dataset_scope.py`), not from a
hardcoded table list. So exposing a view is all it takes to bring its `dataset` values under
the check — and a new `dataset` value fails the loader until it is mapped. Views opt out only via
`tables.<view>.dataset_cross_check.excluded_reason` in that same file, which keeps the
exclusion and its reason beside the view (the reference tables have no `dataset` column; the
registry-built views are built from the map under test).
A view that is neither excluded nor has a `dataset` column fails loudly rather than being
skipped. When you expose a new view, expect the next `load_phenotypes.sh` run to demand a registry
entry whose `dataset` field names whatever values it carries.

The `phenotypes` join key is **`trait_original`, never `trait`**: in every results view
`trait_original` is the phenotype code while `trait` is a display form for most rows
(`HEIGHT_IRN` vs `Height,_inverse-rank_normalized`). Joining on `trait` returns zero rows
silently.

The views listed below use a third spelling: none has `trait` or `trait_original`, and all
call the phenotype code `phenotype`. The list is derived from `configs/datasets.yaml` — a
`tables.<view>` block with a `phenotype` column type and no `trait_original` one:

<!-- BEGIN GENERATED: phenotype-join-views -->

- `hla_associations_v`
- `rcnv_gene_associations_v`
- `rcnv_window_associations_v`

<!-- END GENERATED: phenotype-join-views -->

The joins are
`phenotypes_v p ON p.dataset = 'finngen_hla' AND p.trait_original = h.phenotype` and
`phenotypes_v p ON p.dataset = r.dataset AND p.trait_original = r.phenotype` — note the
second matches `dataset` between the two views (`Collins_rCNV_2022`), which is the BigQuery
`dataset` value, not the registry key `collins_rcnv_2022`. A view whose
trait column is named anything other than `trait_original` must say so in its `tables:` block
in `configs/datasets.yaml`, since the silent zero-row join is otherwise indistinguishable from
"no results".

`rcnv_segments_v` has no phenotype column at all: a segment is associated with several HPO
groups, and they are an `ARRAY<STRING>` (`associated_hpos`). The join is
`CROSS JOIN UNNEST(s.associated_hpos) AS hpo JOIN phenotypes_v p ON p.dataset = s.dataset AND
p.trait_original = hpo` — one output row per (segment, phenotype). Equating the array column
itself to `trait_original` is a type error rather than a zero-row join, so this shape fails
loudly; what does not is forgetting that the row count multiplies.

## 7. Deploy

1. **datasets.yaml-only changes** (metadata, pseudo flag, a new mapping rule): run
   `./scripts/deploy.sh`. It syncs the sibling repos (best-effort), rebuilds the
   `datasets-config` ConfigMap, and restarts results-api / db-api so they pick it up.
2. **results-api path/code changes**: commit and push `genetics-results-api`, then
   `./scripts/build.sh results-api` (or `build-all.sh`) to build+push a new image, then
   `./scripts/deploy.sh` (or `./scripts/rollout.sh results-api <tag>`). `deploy.sh` alone
   does **not** rebuild images.
3. **BigQuery view changes**: apply the updated `schemas/*_v.sql` to BigQuery and load the
   base-table rows via the db repo's pipeline.

## 8. Verify

- `GET /api/v1/datasets` lists the dataset with the expected `products` (e.g.
  `"credible_sets": true`) and `pseudo_credible_sets` flag.
- Hit the relevant endpoint (e.g. `/api/v1/credible_sets_by_gene/<gene>`,
  `/api/v1/summary_stats/<resource>/<data_type>?variants=...&phenotypes=...`, or
  `/api/v1/summary_stats_by_region/<resource>/<data_type>/<chr:start-end>?phenotypes=...`)
  and confirm rows come back for both profiles.
- Ask the agent for the data by gene/phenotype and confirm it finds it (it goes through
  results-api).
- If in BigQuery: `SELECT DISTINCT resource FROM <view> WHERE dataset = '<value>'` returns
  the intended resource id.
- The monitor CronJob (`scripts/monitor/`) checks dataset accessibility and BQ resource
  coverage and will flag drift between expected and actual resources.

## 9. Worked example: IIBDGC IBD/UC/CD pseudo credible sets

Context: the `ibd_gwas` dataset (IIBDGC IBD/UC/CD GWAS meta-analysis) already served
summary statistics. New **pseudo** credible sets were produced for the same three
phenotypes, delivered under `credible_sets/ext_pseudo/` (combined
`EXT_20260610_pseudo_credible_sets.*.tsv.gz` plus per-phenotype files in
`ext_pseudo/individual/iibdgc/{IBD,UC,CD}.report.out.pseudo_cs.*.tsv`), replacing the older
`credible_sets/ext/` location and adding IBD/UC/CD alongside the existing COVID/PGC/GP2.

Changes made (reuse the existing `ibd_gwas` resource/dataset — no new resource):

1. `datasets.yaml`: added `pseudo_credible_sets: true` to `ibd_gwas` in both profiles; added
   a `dataset_to_resource_rules` rule `IIBDGC → ibd_gwas` (lowercase fallback would wrongly
   give `iibdgc`); `sync-datasets.sh`.
2. `genetics-results-api` (both profiles): in `credible_sets.py` repointed the four existing
   external datasets from `ext/` to `ext_pseudo/` and bumped the combined filename, and
   added a new `ibd_gwas` credible-sets entry (prefix `ext_pseudo/individual/iibdgc/`, the
   shared combined `all_cs_file`); the `ibd_gwas` entry's `dataset: IIBDGC` is what
   attributes the shared-combined-file rows correctly in range queries.
3. `genetics-results-db`: updated `credible_sets_v.sql`, `colocalization_v.sql`,
   `coloc_credsets_v.sql` so the `resource` CASE includes `WHEN dataset = 'IIBDGC' THEN
   'ibd_gwas'` (verified with `generate_resource_sql.py lint`). Loading the IIBDGC rows into
   the BQ `credible_sets` table remains a separate data-pipeline step.
4. genetics-mcp-server: no change (reaches data via results-api / db-api).

Result: `dataset_products("ibd_gwas")` reports `credible_sets: true`, the agent's
credible-set tools (which call results-api) return IBD/UC/CD pseudo CS, and the BQ views
label IIBDGC rows as `ibd_gwas` once loaded.

## 10. Worked example: PGC SCZ published fine-mapping next to its pseudo credible sets

Context: `pgc_scz` already served pseudo credible sets from the shared `ext_pseudo/` file. The
published FINEMAP 95 % credible sets (Trubetskoy et al. 2022, ST11a) were munged into the
standard credible-set format and are now served **alongside** them, not in place of them, under
the same `pgc` resource.

Changes made (new dataset, existing resource, own file — not part of the shared `ext_pseudo` one):

1. `genetics-results-munge`: `scripts/munge_pgc_scz_finemap.{py,sh}` plus
   `docs/pgc-scz-finemapping.md`. Output
   `credible_sets/pgc_scz_finemap/2022/PGC_SCZ_2022_credible_sets.tsv.gz` with per-trait files
   under `individual/` and `credible_set_stats.tsv`.
2. `datasets.yaml`: `pgc_scz_finemap` dataset in both profiles (no `pseudo_credible_sets` flag —
   these are real). A `PGC_SCZ%` rule was needed because the existing `PGC` rule is an **exact**
   match and would not have caught `PGC_SCZ_2022`; `sync-datasets.sh`.
3. `genetics-results-api` (both profiles): `credible_sets.py` entry `pgc_scz_finemap` with its own
   `all_cs_file`, `prefix`/`suffix_95` (`.FINEMAP.munged.tsv`) and `stats_file`; `common.py`
   `"PGC_SCZ_2022": ("pgc", "2022")`.
4. `genetics-results-db`: the `PGC_SCZ%` branch added to `credible_sets_v.sql`,
   `colocalization_v.sql` and `coloc_credsets_v.sql` (`generate_resource_sql.py lint`), and the
   file added to `load_credsets_coloc.sh` — **not** `load_pseudo.sh`, since it is real
   fine-mapping — with `PGC_SCZ_2022` added to that script's surgical `DELETE` list.

The point of interest: two datasets under one resource now carry credible sets for the same trait
code (`SCZ`), one pseudo and one fine-mapped. That is intended, but it means a consumer that wants
only genuine fine-mapping must filter on `dataset`, not on `resource`.

## 11. Worked example: FinnGen classical HLA allele associations

Context: a new **data type** on an existing resource, where the association unit is not a
variant. FinnGen R14 ships imputed classical HLA allele results — 187 alleles x 2,808
endpoints — encoded as a variant (`ref='<absent>'`, `alt='A*02:01'`). Reusing `gwas` would have
handed every consumer rows that look variant-keyed but can never join on chr/pos/ref/alt.

Changes made (existing resource `finngen`, new `data_type: hla`, new API vertical, new BQ table):

1. `genetics-results-munge`: `scripts/munge_hla.{py,sh}` + `docs/hla-allele-associations.md`.
   Rewrites `ref`/`alt` into `gene`/`allele`, joins per-allele imputation `info` from the
   `.snpstats` sidecar, and drops the 96 source endpoints with no R14 phenotype metadata.
   Emits **two** artifacts because the data has two query axes: per-phenotype tabix files and
   one combined TSV. Staged to both buckets under `hla/finngen_hla/`.
2. `datasets.yaml`: `finngen_hla` dataset in both profiles (`data_type: hla`, `trait_type:
   mixed`); a `tables.hla_associations_v` block with column descriptions and worked SQL; a
   `finngen_hla%` rule mapping to `finngen` (the lowercase fallback would give `finngen_hla`);
   `sync-datasets.sh`. `hla` added to the `data_type` enum in `datasets-yaml-schema.md`.
3. `genetics-results-api` (both profiles): the per-phenotype files are registered in
   `summary_stats.py`, so the read path is the existing `SumstatsDataAccess` — but the merge
   sort key had to become per-data_type (`SORT_CONFIG_HLA`), because these files have no
   `ref`/`alt` to order on and `create_sort_key` raises on a missing column. New `config/hla.py`
   (gene anchor registry) and `routers/hla.py`, plus `stream_sumstats_positions` for the
   `genes` filter. No startup-check change: per-phenotype `prefix`+`suffix` files are not
   enumerable and are already excluded there.
4. `genetics-results-db`: `schemas/hla_associations{,_v}.sql`, `scripts/load_hla.sh`, the
   `hla_associations` schema + `CHR_STRING_TABLES` entry in `load_data.py`, and the view
   exposed in `datasets.yaml` **and** given `resource_derivation.mode: view_case` there so
   the linter covers it. `hla_associations_v` lists its
   columns explicitly instead of `SELECT *`, because it renames five to the suite's house
   spelling (`mlogp`→`mlog10p`, `sebeta`→`se`, `af_alt`→`af`, `af_alt_cases`→`af_cases`,
   `af_alt_controls`→`af_controls`); a column added to `hla_associations` therefore has to
   be added to the view too, which `tests/test_hla_view_columns.py` enforces against
   `SCHEMAS["hla_associations"]`.
5. `genetics-mcp-server`: `get_hla_by_phenotype` (results-api) and `get_hla_by_allele`
   (BigQuery), plus an HLA section in the chat system prompt.
6. `genetics-results-suite`: no monitor change; `hla_associations_v` is monitored because
   a `dataset_to_resource_rules` entry names it in `applies_to` (`scripts/monitor/views.py`).

Two points of interest. First, **a new data type is not automatically a new storage layout**:
the files are shaped exactly like summary stats and reuse that machinery, so only the ordering
and the router are new. Second, the two artifacts are not redundant — a per-phenotype file
answers "all alleles for this trait" and cannot answer "all traits for this allele", which is
the question that makes MHC pleiotropy visible, so BigQuery is load-bearing rather than a
convenience mirror.

## 12. Worked example: rCNV2 dosage sensitivity, associations, segments and windows

Context: a **BigQuery-only** product. Collins et al. 2022 published a cross-disorder rare-CNV
map — per-gene dosage-sensitivity scores, per-phenotype gene and sliding-window association
statistics, and 163 disease-associated segments — over **54 HPO phenotype groups** rather than
the suite's own trait codes, in **GRCh37**. Nothing about it is variant-keyed or position-
queryable per phenotype, so there is no results-api vertical: the whole product is reached
through BigQuery. It is the shape the checklist's "new view" branch exists for, and the first
one where the phenotype axis and the genome build both differ from the rest of the suite.

Changes made (new resource `rcnv`, one dataset `collins_rcnv_2022`, four tables and four views,
no results-api product config):

1. `genetics-results-munge`: `scripts/munge_rcnv.{py,sh}` with a `--product`
   (`scores` | `genes` | `segments` | `windows`), `scripts/rcnv_liftover_windows.py`, and
   `docs/rcnv-dosage-sensitivity.md` + `docs/rcnv-sliding-windows.md`. Each product is one
   bgzipped TSV with **no tabix index** — nothing here is read by position at request time —
   which is why the script writes its own bgzip pipe instead of using the shared writers.
2. `datasets.yaml`: the `rcnv` resource, the `collins_rcnv_2022` dataset in both profiles
   (`data_type: rcnv`, `trait_type: binary`), a `Collins_rCNV%` rule mapping to `rcnv` scoped to
   the three association views (the lowercase fallback would give `collins_rcnv_2022`), and a
   `tables.<view>` block per view with `exposed: true`, column descriptions and worked SQL.
   `dosage_sensitivity_v` is the exception on `resource_derivation`: it is a single published
   score set with no `dataset` column, so the view appends a constant `'rcnv' AS resource` and
   its block carries `mode: none` with the reason.
3. **The phenotype metadata is derived, not hand-typed**, and it is staged per profile.
   `configs/rcnv_pheno.json` carries the 54 HPO groups with the meta-analysed sample sizes,
   summed from the supplement's Table S2 over only the cohorts that contributed >=300 cases —
   the paper's own inclusion rule. Taking the published `Total` instead overstates controls by
   up to 7x. The command that regenerates it is in section 5 above. Each profile points
   `metadata_file` at the copy staged into its own bucket (`finngen-commons` for finngen,
   `daly-genetics-results` for daly), so a profile whose bucket lacks the file is set to
   `metadata_file: null` until it is staged, and its 54 HPO codes stay unresolved in
   `phenotypes_v` meanwhile — a bucket-access fact recorded at the entry, not a schema
   difference.
4. `genetics-results-db`: `schemas/{dosage_sensitivity,rcnv_gene_associations,rcnv_segments,
   rcnv_window_associations}{,_v}.sql` and a loader per table. **Load order matters**:
   the `collins_rcnv_2022` entry's `dataset` field names `Collins_rCNV_2022`,
   so `scripts/load_phenotypes.sh` fails the whole profile's registry cross-check until at
   least one results table carrying that `dataset` value is loaded.
5. `genetics-results-suite`: no monitor change; the three association views are monitored
   because rules name them in `applies_to` (`scripts/monitor/views.py`). The sandbox schema docs
   and SDK stubs regenerate from `datasets.yaml` (`scripts/gen-sandbox-docs.py`).
6. `genetics-mcp-server`: `get_dosage_sensitivity` and `get_rcnv_associations`, plus the SDK's
   `genetics.dosage_sensitivity()` / `genetics.rcnv()` on the code surface.
7. `genetics-results-api`: **nothing**. The registry entry alone makes the dataset appear in
   `/api/v1/datasets` with no products against it, which is the intended result.

Three points of interest, and they are the reusable ones.

**The phenotype axis is HPO, so the join key is spelled differently.** These views have no
`trait` and no `trait_original`; the phenotype code is `phenotype`, an HPO id with the colon
removed (`HP0012759`), joined to `phenotypes_v` on `dataset = 'Collins_rCNV_2022'` — the
BigQuery value, not the registry key `collins_rcnv_2022`. `rcnv_segments_v` has no phenotype
column at all: a segment is associated with several groups, held as an `ARRAY<STRING>` that has
to be `UNNEST`ed, which multiplies the row count. See the phenotype-join section above.

**A lifted interval table stores both builds, and says which one is the identity.** The suite is
GRCh38; the source is GRCh37. `rcnv_segments` and `rcnv_window_associations` therefore carry
`*_grch37` provenance columns alongside the lifted GRCh38 pair — the GRCh37 values are the
published identity, the GRCh38 ones are what to query with. Two consequences that a consumer
cannot recover from the data: **the lift is lossy** (a few of the 163 segments have NULL GRCh38
coordinates — six in the current load — so a coordinate-window query silently misses them
unless it falls back to the GRCh37 pair, and 4,880 of 267,237 windows are absent entirely), and **the lift is not
structure-preserving** (the published windows are a regular 200 kb / 10 kb-step grid in GRCh37;
the lifted ones are not, so distinct windows are counted on the GRCh37 triple). Both facts are
written into the `tables:` blocks rather than left for a reader to infer, because neither is
visible in a `SELECT *`.

**A BigQuery-only product is a complete product.** It needs no results-api entry, but it does
need every other list a view lives on: `exposed: true`, `resource_derivation`, the monitor's
view list, the phenotype registry mapping, and an MCP tool if an agent is meant to reach it
without writing SQL.

## 13. Worked example: refreshing GenCC and Monarch, a source with no view and no index

Context: the other direction — **not a new dataset, a new release of one**. `gencc` and
`monarch` are API-only resources (`api/yaml_loader.py`'s `_API_ONLY_RESOURCES`): no BigQuery
view, no tabix index, no product config beyond a file path. results-api reads both TSVs out of
GCS at startup and answers `/gene_disease/{gene}` from memory, and the registry entry exists
only so the catalogue and `datasets_v` can describe them. A refresh therefore touches a file
path, a version string and a description — and, as it turned out, rather more than that.

Changes made:

1. `genetics-results-munge`: `scripts/munge_gene_disease.{py,sh}` with a `--product`
   (`gencc` | `monarch`) and `docs/gene-disease-associations.md`. GenCC is a validating
   pass-through; Monarch concatenates the KG's causal and non-causal gene-disease exports,
   drops the non-gene, non-human and negated rows and collapses verbatim duplicates.
2. GCS: the new files are staged under **version-bearing names**
   (`gencc-submissions-export.<download date>.tsv`,
   `monarch-gene_to_disease.<kg release>.tsv`) alongside the ones they replace, which stay.
3. `genetics-results-api`: the `daly` profile's `gene_disease.py` points at the new names.
   `_read_tsv` now reads every column as text; Monarch's `uuid_from` is declared per profile.
4. `datasets.yaml`: `version`, `publication_date` and `description` on the **daly** entries
   only — the finngen profile reads its own copies out of `finngen-commons`, which this
   refresh did not touch, and its entries would be wrong if they claimed the new release.
   They followed once the same files were staged there: both profiles now read the same
   dated exports and carry the same `uuid_from`.
5. `genetics-mcp-server`: the `get_gene_disease_associations` description and the SDK's
   `gene_disease()` docstring; `docs/chat-tool-reference.md` here carries the tool description
   verbatim and is not generated, so it is edited by hand in the same commit.

Four points of interest, and they generalise past this dataset.

**A published file path is a cutover switch, so never overwrite one.** Publishing under a
version-bearing name and editing the profile are two steps, which means the previous release
stays readable until the second one lands and a rollback is a one-line revert. Overwriting in
place cuts every profile reading that path over at upload time, at whatever moment the next pod
restarts, with nothing to roll back to. It also makes "which release is deployed?" unanswerable
from the bucket.

**A source's quoting is part of its schema, and type inference will find that out for you.**
GenCC's export used to quote every field and now quotes only the fields that need it. Both
parse — but polars had been inferring column types from the first rows of a fully quoted file,
which made everything a string. Unquoted, `submitted_as_submission_id` looks like an integer
for the first few thousand rows and is a UUID further down, and the load raised
`could not parse ... as dtype i64` at startup. Nothing served from this endpoint is numeric, so
`infer_schema_length=0` is both the fix and the honest description of the data. Any reader that
takes its types from a sample of a curated text table has the same latent failure.

**When a source is combined, the column that separates the parts has to reach the API.** The
Monarch release contracted — about a quarter of the gene-disease pairs the previous file
carried are in no current export — so the non-causal file is taken as well, and Orphanet
arrives with it. That makes `causes` and `gene_associated_with_condition` rows neighbours in
one table, which they were never meant to be, so the Biolink predicate is mapped onto
`classification`. That column already held GenCC's validity vocabulary: `/gene_disease`'s
`output_columns` are a **harmonization of per-source vocabularies, not a shared one** — as
`submitter` has always shown, holding both `Ambry Genetics` and `infores:omim`. Adding a
Monarch-only column instead would have broken that shape and left every GenCC row with an
`NA` in it.

**A synthesised identifier must key on everything the file distinguishes.** Monarch ships no
per-row id, so results-api composes one. Composed from subject, object and source it was
unique in the old causal-only file and collides in the combined one, where the same gene,
disease and source appear under two predicates. The key is now declared per profile
(`uuid_from`), because a profile can lag behind on the old three-column-unique file while its
bucket is not readable from here, as finngen's did — a config key that says which columns *this
file* needs is honest where a shared constant would have been a guess.

## 14. Worked example: EstBB-UKBB NMR metabolic trait credible sets

Context: a **published credible-set dataset whose source publishes no effect size**, and the
first `metaboQTL` rows in `credible_sets_v`. Tambets et al. 2026 fine-mapped 249 Nightingale NMR
biomarkers with SuSiE and deposited the credible sets on Zenodo. The table carries
`molecular_trait_id, region, variant, chr, pos, ref, alt, maf, cs_id, cs_index, alpha1..alpha10,
pip, z` — and nothing else. No beta, no standard error, no p-value.

Changes made (new resource `nmr_ukbb_est`, one dataset of the same name whose `dataset` column
value is also that string, no new view):

1. `genetics-results-munge`: `scripts/munge_nmr_meta.{py,sh}`, `scripts/nmr_meta_phenotypes.py`
   and `docs/nmr-metabolic-trait-finemapping.md`.
2. `datasets.yaml`: the `nmr_ukbb_est` resource, the dataset in both profiles, and an exact-match
   `nmr_ukbb_est` rule. The value deliberately does not start with `UKB`: the `UKB%` rule would
   otherwise claim it for the `ukbb` resource, and the GWAS is an EstBB + UK Biobank meta-analysis.
3. `genetics-results-api`: a `credible_sets.py` entry in the daly profile first (the finngen
   one followed once its bucket was staged) and a new `quantitative_pheweb` metadata
   harmonizer; the entry's `dataset` field covers attribution.
4. `genetics-results-db`: the same new harmonizer in `build_phenotypes.py`, the file added to
   `load_credsets_coloc.sh`, an `ABSENT_FROM_RESULTS` entry scoped to `finngen` until the rows
   were loaded there too (then removed, since `validate()` fails on a listed name that is
   live), and `credible_sets.beta` relaxed to nullable.

Five points of interest, all of which generalise.

**A dataset can need a second source to be loadable at all.** The companion Zenodo record
(10.5281/zenodo.18377015) holds the same cohort's published BETA, SE and LOG10P at every
genome-wide significant lead variant. Without it this dataset would have had a derived effect
size and no way to check it; with it, 49,815 rows carry the authors' own numbers and the derived
remainder is calibrated against them per trait. Look for the companion record before deciding a
column is underivable.

**Derived columns need a calibration, not just a formula.** The textbook conversion from z, MAF
and n assumes the trait has unit residual variance. It does not, once covariates are regressed
out: assuming 1 made |beta| 8 % too large on the median trait and 21 % on the worst. The fix was
to fit one scale per trait against the published standard errors. A formula that is right in
shape and wrong in scale produces numbers nobody will question.

**Allele orientation is worth proving, not inferring.** The fine-mapping file's `z` is signed on
the *reference* allele while its own companion file's is signed on the alternative one. Both are
correctly labelled against GRCh38; only their sign convention differs. The munge re-asserts the
negation on every run, because the failure mode is a file that loads, indexes and queries
perfectly with every direction of effect reversed.

**A `NOT NULL` column is a claim about every dataset that will ever be loaded.**
`credible_sets.beta` was `NOT NULL` while `mlog10p` and `se` beside it were not — incidental
rather than designed, and it blocked this load outright for the 5,004 rows whose source z-score
overflowed. Relaxing a BigQuery column is one-way without a table rebuild, so it is worth asking
early whether a required column is genuinely required.

**A profile you cannot stage into gets a registry entry and nothing else.** `finngen-commons` was
not writable from where this landed, so until it was staged the finngen profile had the
`datasets.yaml` entry (which lists the dataset in `/datasets` with no products) but no
`credible_sets.py` entry — pointing at an unstaged `all_cs_file` would fail that deployment's
startup, since `startup_checks` tabix-header-checks every configured path. The same reasoning
governs `metadata_file` and a profile's `genes.py` `exon_file_by_version`.

## 15. Worked example: BRaVa cross-ancestry exome gene burden

Context: a **second source for an existing view and an existing API product shape** — no new
view, no new endpoint, no DDL. BRaVa's gene-level meta-analysis loads into
`gene_burden_results` beside Genebass, and two source shapes had nowhere to go in that
layout: the source's test classes (class Burden with type Inverse variance weighted is loaded;
the Stouffer burden rows and the SKAT and SKAT-O rows, p-value only, are not) and up to six
ancestry strata per phenotype, varying by phenotype.

Changes made (new resource `brava`, dataset `brava_gene_based` in both profiles):

1. `genetics-results-munge`: `scripts/munge_brava.{py,sh}`, `scripts/brava_phenotypes.py`.
2. `datasets.yaml`: the `brava` resource, `profiles.<profile>.datasets.brava_gene_based`, an exact
   `BRaVa` rule scoped to `gene_burden_results_v`, and the `gene_burden_results_v` text and
   worked example describing the two conventions below.
3. `genetics-results-api`: a `gene_based_results.py` entry in each profile, plus a new
   `pheweb` metadata harmonizer; the entry's `dataset: BRaVa` covers attribution.
4. `genetics-results-db`: the same new harmonizer in `build_phenotypes.py`.

Three points of interest.

**Rows a schema cannot carry are dropped, not widened.** `gene_burden_results.beta` is
`NOT NULL`, so only the Burden inverse-variance-weighted rows load; Stouffer, SKAT and SKAT-O
are not loaded rather than relaxing the column for a dataset that will never fill it.

**A dimension with nowhere to go can become part of the phenotype code.** The ancestry strata
are `<code>|<STRATUM>` in `trait_original` (the cross-ancestry meta keeps the bare code), which
needs no column, no view change and no router change, and gives exact per-stratum
`phenotypes_v` rows and `n_cases`/`n_controls`. `|` round-trips through the results-api path
and query parameters unencoded.

**A composite `annotation` stays enumerable.** BRaVa's mask x max-MAF pair is one
`<mask>|MAF<<cutoff>` string, so the existing `categorical_columns` entry (`annotation`
scoped by `resource`) keeps serving its values — nothing lists them by hand.

**A second source into an existing view still changes agent-facing text.** `brava` had to be
added to the dataset list in `get_gene_based_results`'s description and to the resource enum
in `get_gene_based_results_by_phenotype`'s (in genetics-mcp-server, and to the SDK's
`gene_burden()` docstring), the phenotype-parameter text had to spell the `AFib|EUR` shape,
and the prompt bullet warning that a missing gene may only have been filtered had to name
BRaVa beside Genebass — the combined file behind the gene-keyed call is the same mlog10p > 4
cut, while the per-trait call is unfiltered. `gen-doc-blocks.py --check --mcp-src` catches a
tool-surface change here as staleness, but no gate requires that a resource be *named* in a
description — a convention the tool descriptions do not state is one the agent will not use.

## 16. Worked example: sandbox custom GWAS served from the userresults bucket

Context: results that **already exist in a bucket, in a pipeline's own layout, and keep
arriving**. FinnGen sandbox users run custom GWAS with the REGENIE unmodifiable pipeline
(docs.finngen.fi, "Custom GWAS tools"); the pipeline publishes each run to
`gs://finngen-production-library-green/finngen_R<N>/sandbox_custom_gwas/<run>/`, the
fine-mapping and HLA pipelines write into the same folder, and userresults.finngen.fi is
fed from there. The ask was to let users query their own runs through the API and the
agent with **no ingestion**: nothing staged, nothing munged, a run visible as soon as it
lands. Every other dataset in this document is staged into `finngen-commons` first.

Changes made (three new resources `finngen_custom_r14` / `_r13` / `_r12`, finngen profile
only, new results-api serving path, nothing in BigQuery):

1. `datasets.yaml`: the three `resources:` blocks and four finngen-profile datasets
   (`finngen_custom_r{14,13,12}_gwas`, `data_type: gwas`, and `finngen_custom_r14_hla`,
   `data_type: hla`; all `trait_type: mixed`, `publication_date: "NA"`). **`metadata_file`
   and `metadata_harmonizer` are both null on purpose**: there is no file — each run has
   its own `metadata.json` — and db-api's `build_phenotypes.py` opens every non-null path.
   results-api supplies the source itself (below), so these datasets get `/datasets`
   stats, `/resource_metadata` rows and search-index entries despite the nulls; in
   BigQuery they simply do not exist, and `phenotypes_v` never lists them. No
   `dataset_to_resource_rules` entry, for the same reason.
2. `genetics-results-api`, profile config: `app/config/profiles/finngen/custom_gwas.py`
   lists the releases (bucket, prefix, the dataset ids, whether the release still receives
   runs); `summary_stats.py` and `credible_sets.py` entries reference a release by
   `catalog: <id>` instead of `prefix`/`suffix`; the daly profile's `custom_gwas.py` lists
   nothing.
3. `genetics-results-api`, serving path (see its `docs/project-spec.md`, "Sandbox custom
   GWAS"): a per-release **catalog** built from one listing of the prefix and refreshed in
   the background; a `custom_gwas_finemap` data source that translates the pipeline's
   SuSiE member and summary TSVs into the served credible-set columns on read; an
   `unindexed` summary-stats path that reads a run's small HLA file whole and widens
   `ref`/`alt` into `gene`/`allele`; a `custom_gwas` metadata harmonizer fed from the
   catalog through a synthetic `catalog://<release>` source.
4. `genetics-mcp-server`: no new tools — every existing per-phenotype tool takes a
   `resource`. The `resource` descriptions of the summary-stats, per-phenotype
   credible-set and HLA tools name the custom resources in hints appended only where
   the deployment serves them, `search_phenotypes` gained an optional `resource` (the
   only way it finds a run), and the system prompt gained a section that says the runs
   are reached on request only and named as a user's run in the answer — rendered, like
   the hints, from results-api's `GET /datasets/on_request`, so the daly deployment
   never mentions them.
5. **On request only.** The four datasets carry `on_request: true` in the registry. A
   user's run is an unreviewed analysis, so it must never reach an answer nobody asked
   for: results-api keeps such datasets out of `/datasets` unless the request filters on
   their resource, and their phenotypes out of `/search` unless `resources=` names it —
   the two surfaces that would otherwise put a run next to release results. The data
   endpoints need no gate; the resource is in their path. genetics-results-db's loader
   emits no `datasets` row for a flagged entry, and the only provenance served per run
   is the day it was written — not who ran it.

Five things this example is for. **Some data is served only on request.** A dataset can be fully served and still absent from every default listing and search; `on_request` is the registry flag for that, and it gates a whole resource (see `docs/datasets-yaml-schema.md`). **A release is a resource, not a version.** A run name
is unique within a release only (79 R14 names also exist under R13) and 49 R14 names are
core endpoint codes, so neither one resource for all releases nor folding them into
`finngen` was possible without a release selector no endpoint has; a resource per release
makes every existing tool release-aware for free. **A listing is not ingestion, but it is
needed.** In R14 the folder is the phenotype, so a path template would do; in R12 and R13
the folder is the run *title* and can hold several phenotypes' files, and a few percent of
names were run more than once under different titles. Only a listing resolves those, and
the catalog's rule (the run titled after the phenotype wins, else the newest) is written
down where the listing is parsed. **Visibility is shared.** The bucket records no owner
(`submitter_email` is empty on nearly every run), so "my GWAS" is whatever run name the
user gives, exactly as in the userresults browser; the prompt tells the agent to ask when
a name is ambiguous rather than guess. **Column sets vary within one resource.** R12 files
have no `info`, R13 files no case/control frequencies, and a continuous trait none in any
release, so the sumstats path caches headers per object rather than per config entry — for
every entry, not only catalog-backed ones, since a `prefix` is no guarantee of one shape
either (the R13 MVP meta-analysis prefixes mix 43-, 54- and 65-column files). The shared
union-of-columns merge already served NA for a missing column; a per-entry header cache
misaligned rows.

Out of scope, deliberately: the fine-mapping pipeline's full-region `SUSIE.snp.bgz` and
the FINEMAP outputs, the 99% sets, autoreporting, and any cross-run index (by-variant,
by-gene, by-region, coloc, PheWAS) — each would need a combined file, which is the
ingestion the ask excluded.

## 17. Worked example: ASC 2026 autism exome counts, a release with no p-values

Context: the Autism Sequencing Consortium's 2026 exome release (Satterstrom, Auwerx, Fu et
al., medRxiv 10.64898/2026.08.24.26360398) ships two files: one row per gene with a TADA
Bayes factor, a Bayesian FDR, a QC flag and 42 count columns (7 variant classes x de novo
proband/sibling, transmitted/untransmitted, case/control), and one row per variant with six
allele counts. **There is no p-value, effect size or allele frequency anywhere in it**, and
the standing rule for this suite is that a served statistic comes from the source, never
derived on the way in. That rules out both exome tables: `gene_burden_results` and
`exome_variant_results` make `mlog10p` and `beta` NOT NULL, and filling them from counts
is exactly the derivation the rule forbids. Relabelling the FDR as a p-value would mislead the
browser's `mlog10p > 4` cut, and relaxing NOT NULL is a one-way rebuild of a 343M-row table.
So this is a **BigQuery-only product in the rCNV shape**, with three tables of its own.

Changes made (new resource `asc2`, datasets `asc_gene_based` + `asc_exome` sharing
`dataset: ASC2`, three tables and views, no results-api product config):

1. `genetics-results-munge`: `scripts/munge_asc.py`. The gene file is melted the way the
   burden munges melt their annotation classes — one row per gene x `variant_class` x
   `inheritance_mode` with `n_affected` / `n_unaffected` as the pair the mode contrasts —
   and the Bayes factor, FDR and flag go to a second one-row-per-gene table, so both
   `variant_class` and `inheritance_mode` are enumerable columns and a later de novo release
   (DDD, Epi25) fits without a schema. The variant file
   stays wide: six count columns, source names kept. The statistics are read **as strings**
   so `1.2272e+73` reaches BigQuery as spelled. Genes join GENCODE **v29**, which the
   release's VEP 95 ids match completely (v39 loses 57). The shared writer grew
   `mlog10p_col=None` for a product with no filter column, rather than the script growing
   its own bgzip pipe.
2. `datasets.yaml`: the `asc2` resource; both entries in both profiles with the paper's
   sample sizes (38,680 probands + 23,749 cases against 9,567 siblings + 23,749 controls) as
   one binary phenotype `ASD`; an exact-match `ASC2` rule scoped to the three views; a
   `tables.<view>` block per view. `data_type` reuses `gene_based` and `exome` — the
   table is new, the kind of data is not.
3. `genetics-results-db`: `schemas/exome_gene_counts{,_v}.sql`,
   `exome_gene_bayes_results{,_v}.sql`, `exome_variant_counts{,_v}.sql`, all partitioned by
   `chr` and clustered `dataset, gene, trait` like the burden tables; `scripts/load_asc.sh`
   deletes `dataset = 'ASC2'` from each and appends, so it is idempotent and independent of
   the Genebass truncate. The entry is in both profiles' registries and both deployments
   are loaded, so `ABSENT_FROM_RESULTS` carries no `ASC2` entry.
4. `genetics-results-suite`: no monitor change; the three views are monitored because rules
   name them in `applies_to` (`scripts/monitor/views.py`). The sandbox schema docs regenerate
   from `datasets.yaml`.
5. `genetics-mcp-server`: no tool. The "what is in the database" paragraph of both system
   prompts names the three views; `get_database_schema` lists them because its table
   enumeration is derived from the schema docs.
6. `genetics-results-api` and the browser: **nothing**. Whether the gene page should show
   these counts beside the burden results is a separate decision, deferred.

Three facts that shaped the tables, none of which a `SELECT *` reveals — so each is written
into the view's `tables:` block:

**The FDR is not a function of the Bayes factor.** The paper's Bayesian FDR is the running
mean of (1 - posterior probability) down the BF-ranked list, so the 6,860 genes floored at
BF = 1 carry FDRs from 0.766 to 0.816 and `ORDER BY bayes_factor` does not order by `fdr`.
Rank and threshold on `fdr`; the paper's 253 and 696 reproduce as `fdr < 0.001` /
`fdr < 0.05` with `AND NOT qc_flagged`, and that reproduction was the acceptance test.

**The gene counts are not sums of the variant counts.** The gene file holds "independent"
counts (one variant per person per gene, LOFTEE-filtered inherited and case-control PTVs):
de novo proband PTVs total 6,279 there and 6,470 in the variant file. The two tables are
loaded independently and neither is re-aggregated from the other. The CNV classes (DEL, DUP)
exist only at gene level.

**The gene file is autosomal; the variant file is not.** TADA ran on the autosomes, so
`exome_gene_bayes_results` has 20,893 genes and no chr 23; `exome_variant_counts` carries
chrX (23) and chrY (24) rows. All 7,045,150 rows are loaded, because with no test
statistic there is no analogue of the `mlog10p > 4` cut the other variant loads apply.
They cover 7,045,130 variants: the release gives 20 "other splice" SNVs a PTV row for their
de novo counts and a second row for their inherited and case-control counts, and both are
kept, so the table's key is the variant plus `variant_class`.

**Two more sources share the variant table, and their columns only partly overlap.** The
SCHEMA2 and BipEx2 variant files also carry counts and no per-variant statistic, so their
counts load into `exome_variant_counts` (`munge_exome_variant_counts.py --dataset`,
`load_exome_variant_counts.sh <dataset>`, registry entries `schema_exome` and `bipex_exome`)
rather than being turned into an odds ratio for `exome_variant_results`. They have case and
control allele counts with allele numbers, and SCHEMA2 one de novo count, but no sibling or
transmission counts and no variant class; ASC2 has those and no allele numbers. The table therefore keeps NOT NULL only on what
both carry, and a column a source lacks is NULL for it — never zero, which would read as a
count. `gnomad_af`, which only ASC2 had, is not in the table. Every variant of the two
files that has a gene is loaded, and the source's `in_analysis` flag is a column: the
analysed set is a filter, not the table, because most rows are variants the study observed
and did not test. The view's `tables:` block says so.

**SCHEMA1, the 2021 SCHEMA release, is a fourth source and its own dataset** (`schema1_exome`
and `schema1_gene_based`, resource `schema1`), served beside SCHEMA2 rather than replaced by
it. It differs from the other three in how it gets there: the release is GRCh37 on GENCODE
v19, so the munge lifts every variant to GRCh38 and checks it against the GRCh38 reference
(`genetics-results-munge/scripts/liftover_variants.py`), keeps only the release's `meta`
rows (its analysis set), and gives a gene v39 no longer has its v19 symbol. Rows the source
left without a consequence are dropped, and the release's per-variant statistics are not
loaded, as a user ruling: SCHEMA1 goes in as counts, like SCHEMA2. Its gene burden rows
carry the release's own masks (`Class_I`, `Class_II`) and its `meta` p-value, not SCHEMA2's
mask names, so the two cannot be compared by filtering on one `annotation` value.

## 18. Gene-set collections for the sandbox

Gene sets are not served by results-api or BigQuery: they are a bundle baked into the sandbox
image for `genetics.enrichment` (`docs/project-spec.md`, "What the sandbox offers a script beyond the data"). To
refresh them or add a collection:

1. **genetics-results-munge** — a new MSigDB subcollection goes into `MSIGDB_COLLECTIONS` in
   `scripts/build_gene_sets.py` (a source other than MSigDB, like Reactome, needs its own
   download, `LICENCES` entry and licence guard in that script instead); a new upstream MSigDB or Reactome release needs its entry in
   that script's `LICENCES` table first, since a release with none refuses to build. Run
   `scripts/build_gene_sets.sh --stage` (munge `docs/gene-sets.md`); it uploads the bundle to
   daly's bucket under its release id. Another profile's bucket gets a copy by hand and is
   named by `GENE_SETS_BUCKET` (`docs/environments.md`, private internal repo).
2. **`configs/datasets.yaml`** — set `gene_sets.release` to the new bundle's release id;
   staging refuses any other. If a collection carries a licence id not yet listed, add it to
   `profiles.<profile>.gene_set_licences` for each deployment that may carry it — anything
   unlisted is dropped from that profile's image, and the drop is recorded in the staged
   manifest rather than failing the build (`docs/datasets-yaml-schema.md`, `gene_sets`).
3. **Rebuild and roll out the sandbox image** (`build.sh sandbox` or `build-all.sh`). Check
   the release with `genetics.enrichment.collections()` in a `run_analysis` script.

## 19. Worked example: a release whose cohort set varies per phenotype (R14 meta-analysis)

FinnGen R14 + MVP + UKB + All of Us is one dataset (`FinnGen_R14_MVP_UKBB_AOU`, resource
`finngen_mvp_ukbb_aou`), but each phenotype is pooled from whichever ancestry-split cohorts ran
it. Two levels carry that, and they must not be conflated:

- **Registry, dataset level:** `cohorts: [finngen, mvp, ukb, aou]`, the union of sample collections.
- **Per phenotype:** `contributing_cohorts` (`ARRAY<STRING>`, e.g. `fg`, `aou_eur`,
  `mvp_afr`), a `phenotypes_v` column populated by the R14 phenotype load. It comes from the metadata JSON that `scripts/r14_meta_phenotypes.py` in
  `genetics-results-munge` writes, alongside `cohort_families` and `n_by_cohort`.

Steps specific to this shape: the `FinnGen%MVP_UKBB_AOU%` rule in `dataset_to_resource_rules` must
precede `FinnGen%`, which also matches the new name, and applies to `credible_sets_v` only, since
no colocalization has been computed for a meta-analysis; the entry sets
`pseudo_credible_sets: true` and `trait_type: mixed`. Re-run `load_phenotypes.sh` after the metadata
JSON changes.

## 20. Worked example: CELLxGENE, an externally sourced dataset refreshed weekly

Context: data that **someone else publishes and keeps changing**, served both as BigQuery views
and as a tabix route. Every section above stages a file once, names its path in results-api's
profile config and redeploys; a weekly refresh cannot work that way. CELLxGENE single-cell
expression is the reference implementation (how it runs: "Single-cell expression by cell type"
in `docs/project-spec.md`). What this shape needs that the others do not:

1. **A pointer, not a path.** Each refresh publishes a new release directory and never touches a
   served file; the only object written in place is a small `releases/CURRENT` JSON, written
   last. The deployment names the pointer (the `cell_type_expression_release_pointer` tfvar, which
   is also the on/off switch — no results-api profile names one); results-api re-reads it on a
   timer and warms a new release fully before swapping it in
   (`app/services/data_access_cell_type_expression.py`), so a refresh needs no results-api
   deploy. Its startup check (`app/services/startup_checks.py`) treats an unreadable pointer as
   a warning — a deployment may start before the first release — but a broken release it names
   as an error.
2. **Load before the flip, all-or-none.** The pipeline loads BigQuery after publishing and before
   writing the pointer, so the two sides never name different releases for long. The
   `cellxgene_*` tables share release-local keys, so genetics-results-db's
   `scripts/load_cellxgene.sh` replaces them together with `load_data.py --transaction` and
   writes the release name into a table, which is what lets the monitor compare BigQuery with
   the pointer.
3. **A pipeline image and a schedule.** The pipeline (genetics-results-munge
   `scripts/cellxgene/`, image `docker/cellxgene/Dockerfile`) runs on Cloud Batch from
   `terraform/expression.tf`, started by a Cloud Scheduler job that is created paused. Its image
   runs `--help` on every entry point at build time, so a missing module fails the build rather
   than the first scheduled run.
4. **A rehearsal root.** The pipeline takes a bucket root (`--root`), and the
   `cell_type_expression_release_pointer` tfvar points staging's results-api at the rehearsal
   root, so staging can be refreshed without moving production — and production stays off until
   its own tfvars set the pointer, so publishing a release never turns it on. BigQuery has no
   such split: the driver loads `genetics_results` whatever its root (`expression_bq_dataset` in
   `terraform/variables.tf`), so a rehearsal load replaces the tables production reads.
5. **A profile gate.** Not every brand holds the data, so each view's `tables.<view>.profiles`
   names the profiles that do, the MCP tool is withdrawn by `Settings.disabled_tools` everywhere
   but those profiles with the deployment's `CELL_TYPE_EXPRESSION_ENABLED` flag set, and the
   registry entries merge only once production holds a release — `deploy.sh`'s example-scan
   preflight refuses views with no tables.
6. **A freshness check.** Nothing alerts on a refresh that silently stops, so the monitor checks
   the pointer's age and that BigQuery serves the release it names (`scripts/monitor/health.py`,
   `check_cellxgene_release`).

## 21. Worked example: a second model of an existing GWAS, served on request (FinnGen R12 sex-specific and recessive)

Context: the same endpoints and the same phenotype codes as a GWAS already served, run under
a different model — sex-stratified with a female-male meta-analysis, and recessive. The
summary statistics live in the green library and are read in place. The ask was that neither reach
an answer nobody asked for: a question about a disease is answered from the core release,
the model-specific run only when the user asks for it — the `on_request` shape of §16, for
a second reason. What is specific to this shape:

1. **A resource per release, because `on_request` gates a whole resource.** results-api
   refuses a resource mixing flagged and unflagged datasets, so the runs could not sit under
   `finngen` however natural that looked: `finngen_sex_specific` and `finngen_recessive`
   each carry one flagged entry. The data types are their own as well (`gwas_sex_specific`,
   `gwas_recessive`, added to the enum in `datasets-yaml-schema.md`): they say what a row
   carries, and they are what the chat backend keys on to tell this kind of on-request
   dataset from a sandbox custom GWAS release — results-api's `GET /datasets/on_request`
   answers `(resource, data_type)` and nothing else.
2. **The prompt and the hints render from the answer, per kind.** genetics-mcp-server's
   `prompt_blocks` splits the probe's pairs by type (`r12_model_datasets()` /
   `custom_gwas_resources()`), each kind has its own prompt section and hint list
   (`definitions._R12_MODEL_HINTS`), and the section describes one line per served pair, so
   a deployment serving one model describes one. Nothing static names a resource; the daly
   deployment, whose profile has no entry, emits nothing. The condensed prompt's section
   must not name `get_summary_stats`: on the code surface the SDK stands in for it, and the
   text-derived name gate would drop the whole section there.
3. **A summary-statistics-only resource needs a metadata source.** results-api built a
   resource's phenotype metadata and search entries from its credible-set, exome and
   gene-based products only, so a resource serving nothing but summary statistics had no
   `/resource_metadata` and nothing in `/search` even when named. Summary-statistics
   datasets now back it too (`config_util.get_metadata_dataset_ids_for_resource`); the
   readers dedupe by file, so `finngen_hla` sharing the R14 core file changed nothing for
   `finngen`.
4. **Column mappings that keep the model readable.** The recessive files carry the recessive
   test under FinnGen's native names and the additive one as `*_add`; the mapping
   (`app/config/profiles/r12_model_columns.py`) leaves the unsuffixed statistics recessive
   and prefixes the additive ones `additive_`. The JSON typing of a summary-stat response is
   inferred from the output column *name* (`routers/summary_stats.py`), so `ac_het`,
   `ac_hom`, `mlog10p_diff` and the `_af_cases`/`_af_controls` suffixes were added there, and
   `tests/test_summary_stats.py::TestR12ModelSpecific` asserts the types and the gate.
5. **Nothing in BigQuery.** The sex-specific release ships a cross-endpoint aggregate, but
   SQL has no resource gate: a table would answer a locus question from the sandbox with
   nobody having asked for the model, and the on-request rule could reach it only as
   prose. So no table, no view, no `dataset_to_resource_rules` entry, and the loader gives
   an on-request entry no `datasets_v` and no `phenotypes_v` row.
6. **Phenotype metadata for a subset.** The sex-specific release analysed 2,207 of the 2,469
   endpoints; a metadata file listing all 2,469 would offer 262 traits with no data. The
   munge writes a 2,207-entry file from the release's own sample-count table; the recessive
   release covers the core set and reuses the core file.
7. **Load only what the library holds.** The recessive release's clumped lead tables exist
   in the R12 working bucket only; they were left out rather than published from a
   non-release location (`genetics-results-munge/docs/sex-specific-recessive-gwas.md`).

### A third on-request kind: the FinnGen phenotype-PC GWAS

`finngen_phenotype_pca` follows the same recipe — a resource of its own, a data type of its
own (`gwas_phenotype_pc`), a prompt section and hint list keyed on that type — with one
difference that reached results-api. It has fine-mapping with a combined credible-set file,
and the credible-set routes by variant, gene and region read every resource's combined file
when the request names none. `on_request` therefore also removes a resource from that
default (`config_util.get_default_resources`). A flagged dataset with a combined file needs
nothing further. It is also the first on-request dataset in the daly profile, and its files are
ordinary munged files in the deployment's own bucket, so its registry entry has a
`metadata_file` like any release.

## 22. Worked example: a GWAS Catalog study served as summary statistics only

Context: the Huerta-Chagoya et al. 2024 T2D meta-analysis (GCST90444202) is not in Open
Targets, published no fine-mapping, and the decision was to serve its summary statistics
without building pseudo credible sets (see `docs/project-spec.md` for why). The smallest
possible external GWAS: one file, one phenotype, no BigQuery footprint.

1. `genetics-results-munge`: read the harmoniser's `running.log` next to a Catalog file
   before trusting its coverage. For this study the harmonised file is autosomes only and
   130.3M of the 146.2M submitted variants, the harmoniser having dropped chromosome X and
   the 9.8M variants its reference VCF does not carry, so the product is munged from the
   **submitted** file with `scripts/munge_gwas_catalog_submitted.py`. Its four subcommands
   each stream or sort externally, because 146M rows do not fit a 15 GB machine as a
   DataFrame: `normalize` trims padded alleles and sorts; `lookup` joins the rows to the
   gnomAD annotation table in BigQuery through a GCS external table (the local gnomAD
   streaming join the other munges use needs the sites file on disk, which this machine
   does not have); `orient` takes the allele matching the reference fasta as `ref` and lets
   gnomAD's frequency decide the insertion-or-deletion ambiguities, flipping `beta` and EAF
   where the effect allele was the reference; `compare` checks the result against the munge
   of the Catalog's harmonised file (`scripts/munge_gwas_catalog.py`, which trusts the
   harmoniser's orientation), the independent harmonisation that validates the
   self-oriented one. `scripts/check_sumstat_vs_gnomad.py` is the sample-based gnomAD check
   (random windows: exact matches, ref/alt-swapped rows, AF correlation and plot) that
   replaces the inline AF-AF plot of the DataFrame munges. `orient --stage
   gs://daly-genetics-results/sumstats/HUERTA_CHAGOYA_T2D/` uploads the full and the
   `mlog10p > 4` file with their indexes.
2. `datasets.yaml`: a new resource and a dataset of the same id, `huerta_chagoya_t2d`, in
   both profiles with `metadata_file: null` and the one phenotype inline (`T2D`), the
   `pgc_bip`/`gp2_pd` shape. `cohorts: [ukb, mgb, gera, aou]` because the entry states its
   cohorts and two of them overlap the R14 meta-analysis. No `pseudo_credible_sets` flag, no
   `dataset` field and no `dataset_to_resource_rules` entry: nothing of it is loaded into
   BigQuery, so there is no `dataset` column value to attribute, and a `dataset` value no
   results view carries is a registry claim `build_phenotypes.py`'s cross-check refuses.
3. `genetics-results-api` (both profiles): one `summary_stats.py` entry with `"file"`,
   `"phenotype": "T2D"` and the nine-column mapping. The finngen entry points at the
   `results_api_data/sumstats/` mirror of the same path; the file reaches that bucket only
   when the finngen side copies it (this machine cannot write there), and until then the
   API logs the file as not found and skips it.
4. `genetics-results-db`: nothing. `build_phenotypes.py` emits an inline phenotype list
   under the entry's `dataset` value, and this entry has none, so `T2D` gets no
   `phenotypes_v` row: there is no results view it could join.

Result: `dataset_products("huerta_chagoya_t2d")` reports `summary_stats: true` and nothing
else; `/summary_stats/huerta_chagoya_t2d/gwas` serves it; the agent reaches it through the
summary-statistics tools and the resource aliases (`Huerta-Chagoya`, `TOPMed T2D`,
`GCST90444202`). The browser's `HIDDEN_RESOURCES` set was left alone: it hides the pseudo-CS
resources from credible-set views, which this dataset never appears in.

## 23. Worked example: the protein structure layer, a release read once at startup

Context: a release that is **built by hand and never refreshed in place**, served as
results-api routes, one BigQuery view and SDK functions, on one brand. How it runs: "Protein
structure layer" in `docs/project-spec.md`. It reuses the CELLxGENE shape (§20) — a
`releases/CURRENT` pointer, a rehearsal root, a pointer tfvar that is also the switch, a
profile gate — and differs where that shape assumed a schedule:

1. **No refresh, so a restart.** results-api loads the release the pointer names at startup
   and never swaps it. Moving the pointer changes nothing a running pod serves; the rollout
   order in the project spec ends with a results-api restart for that reason.
2. **No dataset entry.** The release is not a `datasets:` resource: nothing in it is keyed by
   phenotype or dataset, so `configs/datasets.yaml` carries only the view block,
   `tables.missense_residue_v` with its `profiles` gate, and results-api's own
   `protein_structure` profile module names the feature.
3. **The view is loaded outside the pipeline, after the pointer.** `load_missense_residue.sh`
   reads the object results-api serves, by pointer or by release URI, into the dataset it is
   told — there is no all-or-none transaction to order against, because it is one table. The
   release name is stored on every row so the two sides can be compared; nothing compares
   them automatically.
4. **A contract copied into each reader, with a drift test.** results-api, the SDK and the
   browser viewer each hold the slice of munge's `scripts/protein_structure_contract.py` they
   read (`configs/twins.yaml` says why they are not one module). Each repo's test compares
   its copy with the munge module when it can find one and **skips otherwise**:
   `PROTEIN_STRUCTURE_MUNGE_CONTRACT=<path to that file>` makes it run. Changing the contract
   means changing the munge module, each copy, and running those tests with the variable set.
5. **Tools gated twice, and withheld from `/mcp`.** `PROTEIN_STRUCTURE_ENABLED` and the
   profile gate the chat tools as in §20 item 5; the SDK's client functions are gated by
   profile alone (`_PROFILE_GATED`), because the sandbox image carries no deployment flag and
   results-api, which registers no route without a release, is the gate there.

## 24. Worked example: the ENCODE regulatory hub, four views loaded as one release

Context: an annotation product keyed on an element registry rather than on a trait,
BigQuery-only, with its own MCP tools. What it is and why it is shaped as a
cCRE-keyed hub: "ENCODE regulatory hub" in `docs/project-spec.md`. Where it departs from the
template above:

1. **A registry entry with no `dataset` key.** `encode4_regulatory` exists under each
   profile that serves the hub as the product's metadata (version, description, `data_type`), but the views carry
   no `dataset` column for it to name. Each view block therefore sets `resource_derivation` to
   `mode: none` and `dataset_cross_check` to an `excluded_reason` (see
   [datasets-yaml-schema.md](datasets-yaml-schema.md)); the reasons are in the blocks.
2. **Withheld from db-api's resource metadata.** `/schema`'s `resources` block is not
   profile-filtered, so a resource whose views are profile-gated, or carry no `resource`
   column, has to be in genetics-results-db's `_API_ONLY_RESOURCES`
   (`api/yaml_loader.py`) or a profile without the data is told about it. `encode` is there
   for both reasons.
3. **One release, four tables, one transaction.** The views join each other on `ccre_id` and
   `biosample_id`, so they are never replaced one at a time: genetics-results-db's
   `scripts/load_encode.sh <dataset> <release_uri>` takes a release prefix with a
   `manifest.json`, checks staged row counts against it and replaces all four or none. The
   dataset argument has no default, so a rehearsal load cannot land in production by omission.
   The load files' contract and how they are built: genetics-results-munge `README.md`, "ENCODE
   regulatory hub release".
4. **Array columns, so column choice is the cost control.** The per-biosample arrays are
   nearly all of the bytes; the view descriptions, worked examples, tools and prompt all name
   columns and give a literal `chr` for that reason. A new worked example should be dry-run
   against the rehearsal dataset before it is committed.
5. **Gated names stay out of text another profile is shown.** `scripts/test-sandbox-docs.py`
   scans, per profile, the view files and the filtered stubs that profile is shown for the
   names and base-table stems of the views hidden from it. The hub's SDK docstrings are
   filtered away together with its views, so they name them; an ungated view's description
   (`open_chromatin_v.target_gene` among them) avoids the hub's view names and the bare word
   cCRE.
6. **Tools gated by profile and by a deployment flag.** The tools and the hub's prompt blocks
   are offered where the profile is in genetics-mcp-server's `ENCODE_REGULATORY_PROFILES`
   **and** the deployment's `encode_regulatory_enabled` tfvar is true (`deploy.sh` renders it
   into chat-backend's and mcp-server's `ENCODE_REGULATORY_ENABLED`). The views and SDK
   functions follow the profile alone (`profiles:` here, `_PROFILE_GATED` there).
   `scripts/check-example-scans.py`, run by `deploy.sh`, checks every view a profile exposes
   against the live dataset whatever the flag says, so a view declared before its tables are
   loaded refuses the deploy. Enabling the hub on another profile therefore takes, in order:
   copy the release beside that deployment's dataset (a load needs the files in the dataset's
   region); create the four tables and views from genetics-results-db `schemas/`
   (`load_encode.sh` only loads into existing tables; `scripts/setup_bigquery.sh` is the repo's
   way but rebuilds every view in the dataset), then load them with `load_encode.sh`; add the
   profile to the four views' `profiles` here and the registry entry to its `datasets` (then
   `./scripts/sync-datasets.sh`), and to the two `regulatory_elements_by_*` entries of
   genetics-mcp-server's `_PROFILE_GATED`; set `encode_regulatory_enabled = true`.
7. **Rehearsal first.** The release is loaded into `genetics_results_dev` before production
   (`docs/project-spec.md`, "There is no development deployment — and the BigQuery rehearsal
   dataset"); staging can be pointed at it. db-api's allow-list comes from the
   `datasets-config` ConfigMap, so staging answers 403 for the new views until the ConfigMap
   it runs with carries their blocks.

## Checklist

- [ ] Decide: new resource or reuse existing? (`resources:` + registry in `datasets.yaml`)
- [ ] `datasets.yaml`: dataset entry under each target profile (mind `metadata_file` bucket).
- [ ] `datasets.yaml`: `dataset_to_resource_rules` entry if BQ-bound and the lowercase
      fallback is wrong; set `pseudo_credible_sets: true` for pseudo CS.
- [ ] `./scripts/sync-datasets.sh`.
- [ ] genetics-results-api: product config path entry for each profile (matching `id`).
- [ ] `datasets.yaml`: `dataset` on the entry, in each profile, naming the value the
      files carry in their `dataset` column (a list if it differs across views). It feeds
      results-api's per-row resource attribution — shared combined credible-set files, and
      exome/gene-based range queries that would otherwise drop rows whose value is unmapped —
      the `dataset` key of `/v1/datasets`, and the registry cross-check below. Leave it out
      when the data has no `dataset` column anywhere (section 22): the cross-check fails on a
      value no results view contains, as it does on a live value no entry names.
- [ ] genetics-results-db: regenerate/verify `*_v.sql` (`generate_resource_sql.py lint`),
      apply views + load BQ rows if BQ-bound. For a **new** view, each list is a separate
      decision with a separate consequence:
      - `exposed: true` on the view's `tables.<view>` block in `datasets.yaml` — **always**.
        A `tables:` entry only documents the view (it is what the sandbox schema docs are
        generated from); this flag is what makes it queryable. db-api derives its `VIEWS`
        allow-list from the flag (`api/yaml_loader.py`), and `tests/test_exposed_views.py`
        pins the resulting set by name, so a widened or narrowed allow-list fails that test —
        note the pin is a test, not a deploy-time gate. Omit the flag and nothing can reach
        the view.
      - `resource_derivation.mode` on the same block — **required**, and it decides whether
        the generator/linter covers the view: `view_case` if its `resource` has to be
        recovered from a dataset name by a generated `CASE`, `load_time` if that `CASE` is
        applied at load time and stored, `none` (with a `reason`) if the view is
        registry-authoritative or single-source-constant. A wrong `view_case` makes `lint`
        demand a `CASE` the view should not have; a wrong `none` lets the view's `CASE` drift
        from `datasets.yaml` unnoticed.
      - `summary:` on the same block — **required**, a few words naming what the view holds.
        It is the view's row in the schema index (`sandbox/schema/README.md`), which is also
        a section of chat-backend's `code` system prompt, so it is what routes a reader to
        this view among all the others. `gen-sandbox-docs.py` refuses to render a view without
        one rather than emitting a blank cell.
      - `dataset_cross_check.excluded_reason` — **only** if the view contributes no `dataset`
        values to the registry cross-check, and then only with the reason. Omitting it for a
        view with no `dataset` column fails `load_phenotypes.sh` loudly, which is the point.
      - nothing for the monitor: it checks every view a `dataset_to_resource_rules` entry
        names in `applies_to` (`scripts/monitor/views.py`). Exposing a view also brings its
        `dataset` values under the registry cross-check (next item).
- [ ] genetics-results-db: re-run `scripts/load_phenotypes.sh`. Exposing the view
      automatically brings its `dataset` values under the registry cross-check, so the
      loader will fail until an entry's `dataset` field covers them. Skipping this leaves the dataset invisible in
      `datasets_v` and its trait codes unresolvable in `phenotypes_v` — exactly what happened
      to `finngen_hla`.
- [ ] `datasets.yaml`: if a `tables.<view>` block was added or its `columns:` changed,
      re-derive `column_types:` from `genetics_results.INFORMATION_SCHEMA.COLUMNS` (query in
      §6), then `python3 scripts/gen-sandbox-docs.py` and commit the regenerated
      `sandbox/schema/*.md`. `scripts/test-sandbox-docs.py` (which gates `build.sh`) fails
      on any documented column without a type, and on any view without a `summary:`.
- [ ] genetics-mcp-server: usually nothing — unless the data answers a question no existing
      tool shape covers (see the HLA example above). A new tool for data that only some
      profiles serve is withdrawn elsewhere by `Settings.disabled_tools` keyed on
      `CONFIG_PROFILE`, as `get_cell_type_expression` is (only on the profiles in
      `CELL_TYPE_EXPRESSION_PROFILES`, and only where `CELL_TYPE_EXPRESSION_ENABLED` says the deployment configured the data); mirror the
      deployed flags in `tests/golden/tool_surface.json` by regenerating it.
- [ ] genetics-results-browser: usually nothing (API-driven); add a
      `DATASET_LABEL_OVERRIDES` entry only if the raw dataset id needs a clearer label.
- [ ] Data that already lives in a bucket in a pipeline's own layout and keeps arriving? It
      can be served without staging — a catalog-backed results-api entry with
      `metadata_file: null` in the registry; see section 16 for what that costs and excludes.
- [ ] Refreshing an existing dataset rather than adding one? Stage the new file under a
      version-bearing name beside the old one, never over it; bump `version`,
      `publication_date` and `description` on the profiles whose bucket you actually
      restaged; and re-run `scripts/load_phenotypes.sh` so `datasets_v` carries the new
      version. See section 13.
- [ ] Build + roll out results-api if its configs changed; `deploy.sh` for datasets.yaml.
- [ ] Verify `/datasets`, the data endpoint, the agent, and (if applicable) the BQ view —
      for **both** profiles.
