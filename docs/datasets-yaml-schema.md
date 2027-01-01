# datasets.yaml Schema Reference

Canonical schema for `configs/datasets.yaml` -- the single source of truth for dataset
and resource definitions consumed by all services in the genetics results platform.

## Top-level structure

```yaml
# shared across all profiles
resources: { ... }
tables: { ... }
dataset_to_resource_rules: [ ... ]
gene_sets: { ... }

# per-profile
profiles:
  finngen: { ... }
  daly: { ... }
```

## Section: `resources`

Profile-independent metadata for each resource (data source). Used by db-api to expose
human-readable labels, descriptions, and aliases so LLM agents can map user intent to
the correct `resource` filter value.

```yaml
resources:
  <resource_id>:          # string, lowercase, matches `resource` column in BQ views
    label: string         # required -- human-readable display name
    description: string   # required -- one-line description of the resource
    aliases: [string]     # optional (default []) -- alternate names users might use
```

### Collection resources

Some resources represent large collections of sub-studies (e.g. eQTL Catalogue with
hundreds of QTD* datasets). These are declared with extra fields:

```yaml
resources:
  eqtl_catalogue:
    label: "eQTL Catalogue"
    description: "..."
    aliases: []
    collection: true                # flags this as a collection resource
    collection_id_prefix: "qtd"     # lowercase prefix pattern for dataset IDs
    collection_data_types: ["eQTL", "sQTL"]  # data types in the collection
```

**Consumer**: db-api (`_RESOURCE_METADATA`, `_COLLECTION_RESOURCE_PREFIXES`)

## Section: `tables`

Profile-independent metadata for BigQuery view tables. Contains descriptions,
column descriptions, example queries, and categorical column configuration.

```yaml
tables:
  <table_name>:                    # e.g. "credible_sets_v"
    exposed: true                  # optional (default: NOT exposed) -- see below
    profiles: [string]             # optional (default: every profile) -- see below
    summary: string                # required -- a few words for the schema index; see below
    description: string            # required -- table-level description

    resource_derivation:           # required -- how the view's `resource` is produced
      mode: view_case              # view_case | load_time | none -- see below
      reason: string               # required unless mode is view_case

    dataset_cross_check:           # optional -- opt out of the live `dataset` cross-check
      excluded_reason: string      # required when the block is present

    partition_column: string       # optional -- the base table's partitioning column
    clustering_columns: [string]   # optional -- the base table's clustering keys, in order

    columns:                       # optional -- per-column descriptions
      <column_name>: string        # description text; overrides BQ field descriptions

    column_types:                  # required when `columns` is present -- BigQuery types
      <column_name>: string        # data_type verbatim from INFORMATION_SCHEMA.COLUMNS

    examples:                      # optional -- example SQL queries for agents
      - description: string        # what the query demonstrates
        sql: string                # the SQL query text; name views BARE (`FROM <view>`) --
                                   # no project/dataset prefix and no backticks around the
                                   # name (see below)

    categorical_columns:           # optional -- low-cardinality columns exposed in /schema
      <column_name>: string | null
        # null: flat list of distinct values
        # string: values depend on this parent column (e.g. "resource")
```

### Field details for `tables.<table>.summary`

A few words naming what the view holds — the cell the view gets in the index table of
`sandbox/schema/README.md`, which is also a section of chat-backend's `code` system prompt.
It is written rather than derived, and `scripts/gen-sandbox-docs.py` refuses to render a
view without one. Deriving it does not work: the description's first sentence costs ~1,800
characters of prompt to repeat prose the reader already has below the table, and splitting
on `. ` breaks on `Collins et al.` and `(e.g.` as readily as on a sentence end. Keep it
short and distinguishing — what question routes a reader to this view, not what the view
says about itself.

### Field details for `tables.<table>.examples`

`sql:` must name every view by its **bare**, unbackticked name — `FROM credible_sets_v`,
never `FROM genetics_results.credible_sets_v`. These examples
are copied verbatim into `sandbox/schema/<view>.md` and are what a sandboxed agent imitates,
so the convention here becomes the convention in generated queries. db-api sets
`default_dataset` on the job configs it submits, so **BigQuery** resolves a bare name against
whichever dataset that binary serves, which is what lets one binary serve a rehearsal dataset and
`genetics_results` with no change to the SQL. `genetics-results-suite-4h6.53` replaced an
earlier `_qualify_tables` regex rewrite in db-api with this; **the failure mode that
description carried no longer exists** — backticking a bare name used to defeat the rewrite
and reach BigQuery unqualified, whereas BigQuery resolves `` `credible_sets_v` `` against the
default dataset like any other identifier. Backticks stay out of the examples for
consistency, not for correctness. The one way still to get this wrong is silent here and
loud later: **qualifying the name yourself pins the example to one dataset**, and the
allow-list compares fully-qualified ids, so an example carrying the wrong project or dataset
is refused rather than quietly reading the wrong table.

### Field details for `tables.<table>.partition_column` and `tables.<table>.clustering_columns`

The base table's storage layout, declared so the generated schema doc can render a
"Scan pruning" section naming the predicate that keeps a query under the sandbox's
per-query scan cap. The cap matters more than it looks: BigQuery enforces
`maximum_bytes_billed` against its **pre-execution estimate**, and that estimate reflects
partition pruning only — an equality on a clustering key lowers what is billed once the
query runs, but never the number the cap is checked against. So a query that names only a
clustering key (or a derived column such as `resource`) on a large view is refused however
few rows it would return, and the partition column is the one predicate that changes that.
Measured on the view that prompted this: `gene_burden_results_v` filtered on `gene` alone
estimates over the cap on production data; the same query with `chr = <n>` estimates a few
GB.

The layout itself is defined in genetics-results-db's `schemas/*.sql`, so the declaration
here is a **checkable claim**: `scripts/check-example-scans.py`, run by `deploy.sh` once the
target project and dataset are known, reads the live base table and fails the deploy on a
mismatch, warns when a partitioned or clustered base table has no declaration here, and
dry-runs every worked example against the cap. Only the `chr` partition is worth a
predicate in examples; a `clustering_columns` entry is documentation of what cuts cost, not
a filter the examples are required to carry.

### Field details for `tables.<table>.exposed`

An entry in this block **documents** a view: `scripts/gen-sandbox-docs.py` emits one
`sandbox/schema/<view>.md` for every entry, exposed or not. `exposed: true` is the separate,
explicit decision that makes the view **reachable** through db-api's `/query`, `/schema` and
`/tables/{name}/sample`, and that puts its `dataset` values under the registry cross-check
(`genetics-results-db`'s `scripts/live_dataset_scope.py`).

It defaults to **not exposed**, and only the literal `true` counts: an allow-list must not
widen because someone documented a table or mistyped the flag. db-api derives its `VIEWS`
from it (`api/yaml_loader.py::load_views`) and refuses to start when the result is empty;
`genetics-results-db/tests/test_exposed_views.py` pins the resulting set by name, so both a
widening and a narrowing fail that test. Nothing on the deploy path re-checks it.

**Consumers**: db-api (`VIEWS` and the `/query` allow-list), `live_dataset_scope.py`.

### Field details for `tables.<table>.profiles`

Gates a view to the deployments whose `config_profile` is listed, for a view whose data is
loaded on some deployments only. Absent means every profile, so an entry without it is
unaffected. Each name must be a key of the top-level `profiles:` block, and the list must
be non-empty: `scripts/gen-sandbox-docs.py` refuses a misspelled name because it would
silently drop a profile the author meant to include, and an empty list because it hides the
view everywhere while reading as a deliberate scope. The view's `.md` and README row are still
generated as before; the gate is recorded in the generated `_availability.json` beside them,
and each consumer hides the view on a profile outside the list. An unset or unknown profile
hides every gated view at run time and is refused before deploy and at build time.

**Consumers**: `scripts/gen-sandbox-docs.py` (`_availability.json`, `filter_schema_docs`,
`--emit-filtered` for the sandbox image's `/genetics/schema`), `scripts/check-example-scans.py
--profile`, db-api and mcp-server's `schema_docs` (both by `CONFIG_PROFILE`).

### Field details for `tables.<table>.resource_derivation` and `tables.<table>.dataset_cross_check`

Two more per-view decisions that db-api's build scripts read from here rather than from lists
of their own, so that each exception is stored next to the view it is about and carries its
own reason.

`resource_derivation.mode` says how the view's `resource` column is produced.
`view_case` — a `CASE` generated from `dataset_to_resource_rules` sits in `schemas/<view>.sql`
and `generate_resource_sql.py lint` compares it against the rules. `load_time` — the same
`CASE` is applied by the loader and stored on the base table (a clustering key cannot be a
view-derived column), so lint asserts the view SQL contains *no* `CASE`. `none` — `resource`
is not derived from a `dataset` discriminator at all. That includes a view with no `resource`
column at all, such as the ENCODE hub views: a single-source release has no discriminator
for a `CASE` to switch on, and those views carry no `dataset` column either, so they are also
excluded from the cross-check. The mode is required on every entry and
unknown values raise: a view that drops out of the lint scope silently is a `CASE` nobody
compares against the rules.

`dataset_cross_check.excluded_reason` takes a view out of the registry ↔ live-`dataset`
cross-check (`live_dataset_scope.py`). A view that is neither excluded nor carries a
`dataset` / `dataset1` / `dataset2` column fails the loader rather than narrowing the check.

**They are different predicates and neither is derived from the other**, though they select
the same views today: `mode: none` is a claim about where `resource` comes from, exclusion is
a claim about whether the view contributes `dataset` values. `phenotypes_v` and `datasets_v`
are in both for unrelated reasons — their `resource` comes from this registry, *and* they are
built from the mapping the cross-check validates, which would make it self-confirming. A view
can also carry a `dataset` column while its `resource` is a constant. Both sets are pinned by
name in `genetics-results-db/tests/test_derived_view_lists.py`, so a config edit that moves a
view between them fails there.

**Consumers**: `generate_resource_sql.py` (lint scope and the `load_time` assertion),
`live_dataset_scope.py`.

### Field details for `tables.<table>.column_types`

A parallel block to `columns`, keyed by the same column names, whose value is the column's
BigQuery type — **not** a description. It exists because the sandbox schema documentation
(`sandbox/schema/<view>.md`, generated by `scripts/gen-sandbox-docs.py` and baked into the
code-execution image) is the only description of these views a sandboxed agent gets, and a
column with no type there produces SQL that cannot work: `chr` is `INT64`, so both
`chr = 'chr5'` and `chr = '5'` are errors, and `gene_group_ids` is `ARRAY<INT64>`, so it
needs `UNNEST` rather than `=`.

Rules:

- **Every column in `columns` must have an entry**, and no entry may name a column
  `columns` does not document. Both directions are enforced by
  `scripts/test-sandbox-docs.py`, which gates `scripts/build.sh`; `gen-sandbox-docs.py`
  itself refuses to render a view with an untyped column rather than emitting a blank cell.
- The value is `data_type` **copied verbatim** from
  `genetics_results.INFORMATION_SCHEMA.COLUMNS`, not hand-written. That is the spelling
  BigQuery itself uses, including the parameterised forms (`ARRAY<STRING>`,
  `ARRAY<INT64>`, `STRUCT<...>`). `INT`, `float` or prose are rejected by the harness's
  grammar check.
- It is a **separate block rather than a widening of `columns`** to a
  `{description, type}` mapping, deliberately: `configs/datasets.yaml` ships to db-api as a
  ConfigMap (`deploy.sh`) independently of the db-api image, so any shape change to
  `columns` reaches a running pod whose code predates it. db-api's
  `load_column_descriptions` would pass the mapping straight into `/schema`'s
  `description` field, and the browser's schema drawer renders that string as a React
  child. An unknown sibling key is invisible to every existing reader instead.
- Types are **not** re-verified against live BigQuery at build time — the harness is
  offline by design. Re-derive them with the query in
  `docs/adding-datasets.md` whenever a view's SQL changes.

**Consumer**: `scripts/gen-sandbox-docs.py` (the sandbox schema markdown). db-api takes its
`/schema` types from the live BigQuery job schema and ignores this block.

### Field details for `cohorts`

An optional list of short lowercase tokens, one per sample collection whose individuals
contributed to the dataset (`[finngen]`, `[ukb]`, `[decode]`, `[estbb, ukb]`, `[finngen, mvp, ukb, aou]`;
`aou` is All of Us). A meta-analysis
lists every collection it pools. It surfaces unchanged in `GET /v1/datasets` and in
`genetics.datasets()` (emitted only when set, so read it with `.get`).

Do not confuse it with `phenotypes_v.contributing_cohorts`: that is a per-phenotype `ARRAY<STRING>`
of ancestry-split cohort names (`fg`, `aou_eur`, `mvp_afr`, ...) inside one meta-analysis, read from the
dataset's `metadata_file`, and is not a registry field. The R14 phenotype load populates it.

- **Semantics for readers.** A token names a sample *collection*, not a sample set, so the
  registry can establish only that two datasets draw on the same collection(s); the overlap
  fraction is not recorded. The MR module intersects the two lists: a non-empty intersection
  means overlapping samples from the named collection(s), fraction unknown; equal lists mean
  the same collection(s), still with unknown fraction (never one-sample MR: `ukbb_pqtl` and
  `ukbb_finucane` are both `[ukb]` with different sample sets). A list absent on either side
  means *unknown*, not "no overlap". Disjoint lists do not establish independent samples (see
  below). The statement is reported alongside the result and is never used to refuse an
  analysis.
- **Absence of a token is not evidence of absence.** A list records what the entry itself
  documents. Consortium datasets (`pgc`, `gp2`, `covid_hgi`, `iibdgc`) carry one token naming
  the consortium because their entries do not say whether FinnGen or UK Biobank individuals
  are among the cohorts, so they can overlap with a dataset whose list shares no token.
- Entries whose provenance the entry does not state (the eQTL Catalogue collection, the
  Open Targets GWAS collection, `finngen_nmr`) leave the field out. The field is set on the
  association-result data types the MR module consumes (`gwas`, `pqtl`, `eqtl`, `caqtl`,
  `metaboqtl`, `asmqtl`, `mixed`) whose entry states its provenance, and left out elsewhere
  (`hla`, exome, gene-based and annotation entries).
- Tokens are free-form; keep one spelling per collection across entries.

### Field details for `tables.<table>.categorical_columns`

The value for each categorical column entry controls how distinct values are fetched:

| Value  | Meaning |
|--------|---------|
| `null` | Independent -- all distinct values returned as a flat list |
| a column name (`"resource"`; `"resource1"` / `"resource2"` in `colocalization_v`) | Dependent -- distinct values grouped by the named parent column |

Example: `dataset: "resource"` means the allowed dataset values differ per resource.

**Consumer**: db-api (`_TABLE_DESCRIPTIONS`, `_COLUMN_DESCRIPTIONS`, `_TABLE_EXAMPLES`, `_CATEGORICAL_COLUMNS`)

## Section: `dataset_to_resource_rules`

Ordered list of pattern-based rules mapping the `dataset` column values in BigQuery
tables to `resource` identifiers. Used to generate SQL `CASE/WHEN` expressions in
BigQuery views, and by the results-api for Python-side mapping.

Rules are evaluated top-to-bottom; the first matching rule wins. A fallback rule
with `pattern: "*"` should be last.

```yaml
dataset_to_resource_rules:
  - pattern: string        # required -- SQL LIKE pattern (% for wildcard) or "*" for fallback
    resource: string|null  # required -- resource_id to assign, or null when using transform
    transform: string      # optional -- transformation to apply (only "lowercase" supported)
    comment: string        # optional -- explains why the rule exists
```

### Pattern semantics

| Pattern | SQL equivalent | Matches |
|---------|---------------|---------|
| `"FinnGen%MVP_UKBB_AOU%"` | `dataset LIKE 'FinnGen%MVP_UKBB_AOU%'` | FinnGen_R14_MVP_UKBB_AOU |
| `"FinnGen%"` | `dataset LIKE 'FinnGen%'` | All other FinnGen datasets |
| `"genebass"` | `dataset = 'genebass'` | Exact match |
| `"*"` + `transform: "lowercase"` | `ELSE LOWER(dataset)` | Fallback: lowercased dataset name becomes resource |

**Order matters**: more specific patterns must come before broader ones (e.g.
`FinnGen%MVP_UKBB_AOU%` before `FinnGen%`).

An exact rule is also worth writing where the `*` fallback already yields the right resource
(`BRaVa` → `brava`): `scripts/monitor/bq_summary.py` derives the resources it expects in each
view from the rules that carry `applies_to`, so a dataset resolved only by the fallback is
monitored by nothing.

Different views may use different subsets of these rules. The `applies_to` field
(optional) restricts a rule to specific views:

```yaml
  - pattern: "genebass"
    resource: "genebass"
    applies_to: ["exome_variant_results_v", "gene_burden_results_v"]
```

When `applies_to` is omitted, the rule applies to all views that use resource mapping.

### Design note: version is not part of mapping rules

The mapping rules resolve dataset→resource only. The API's Python-side consumer also
needs a `(resource, version)` tuple, but version is always resolved from the profile's
dataset registry (`profiles.<profile>.datasets.<id>.version`), not from the mapping
rules. This keeps the rules focused on SQL view generation and resource lookup.

**Consumer**: db SQL view generation script, results-api dataset-to-resource mapper

## Section: `gene_sets`

Profile-independent pin for the gene-set bundle baked into the sandbox image.

```yaml
gene_sets:
  release: string|null   # the bundle's release id, <raw YYYYMMDD>.hgnc<YYYYMMDD>.gencode<N>;
                         # null = no bundle built
```

`release` is what build-time staging (`scripts/stage-gene-sets.py`) compares the bundle
manifest's `bundle.release_id` against; null is refused, not treated as "any".
`profiles.<p>.gene_set_licences` is the allowlist the same staging step checks each
collection's licence id against — an SPDX id, or `LicenseRef-*` for terms SPDX has no id for.
A collection the deployment cannot carry (share-alike, a licence needing a commercial
agreement, or `LicenseRef-HPO` outside daly) is dropped from the
staged bundle, and the drop is recorded in the staged manifest. It does not fail the build,
because every bundle carries such a collection for some deployment. The enforcement lives in
the staging script, not in this config: its `fetch` step verifies the pin and checksums on the
build host, and its `filter` step drops collections in the sandbox image's builder stage,
reading the pin and allowlist from the build's own copy of this file rather than from the
unchecksummed `policy.json` that `fetch` writes.

Only daly lists `LicenseRef-HPO`, MSigDB's `c5.hpo`: the HPO's own terms (cite the
consortium, show the version, do not alter the content) suit an academic deployment, and its
OMIM/Orphanet-derived annotations have not been cleared for the commercial-partner one.

## Section: `profiles`

Per-deployment-profile configuration. Each profile has its own dataset registry and
GCS bucket paths. The two current profiles are `finngen` (internal FinnGen access) and
`daly` (Broad-hosted copy with different bucket paths).

```yaml
profiles:
  <profile_name>:
    gene_set_licences: [string]  # licence ids the sandbox gene-set bundle may contain in
                                 # this deployment; see `gene_sets` above
    datasets:
      <dataset_id>:              # stable identifier referenced by product configs
        resource: string         # required -- resource_id (must exist in `resources`)
        version: string          # required -- human-readable version label
        description: string      # required -- dataset description surfaced to API users
        author: string           # required -- study author / consortium
        publication_date: string # required -- YYYY-MM-DD or "NA"
        data_type: string        # required -- see enum below
        trait_type: string|null  # required -- see enum below; null for non-association data

        # optional fields
        dataset: string|[string]         # the `dataset` column value of this entry's rows in the
                                         # results views and results-api files (FinnGen_SomaScan
                                         # for finngen_somascan); a list where one entry appears
                                         # under two values across views; absent when the data
                                         # carries no such label
        metadata_file: string|null       # GCS path to per-phenotype metadata (null if none)
        metadata_harmonizer: string|null # harmonizer type name, or null
        n_samples: integer               # total sample size
        n_cases: integer                 # case count (binary traits)
        n_controls: integer              # control count (binary traits)
        n_phenotypes: integer            # number of phenotypes
        pseudo_credible_sets: boolean    # true if credible sets are pseudo (not fine-mapped)
        cohorts: [string]                # lowercase tokens naming the sample collections whose
                                         # individuals contributed (finngen, ukb, decode, ...);
                                         # see "Field details for `cohorts`" below
        on_request: boolean              # true: served only when a request names the resource;
                                         # absent from default search and the /datasets catalogue
        collection: boolean              # true if this is a collection of sub-studies
        subdataset_id_field: string      # field identifying sub-studies (when collection=true)
        substudy_metadata: boolean       # true: metadata_file lists the dataset's sub-studies
                                         # (one row per results file), not phenotypes; see below
        qtl_types: [string]              # QTL types in collection (e.g. ["eQTL", "sQTL"])
        phenotypes:                      # inline phenotype list (small fixed-phenotype datasets);
                                         # the source of the dataset's phenotypes_v rows when
                                         # it has no metadata_file
          - phenotype_code: string
            phenotype_string: string
            n_cases: integer
            n_controls: integer
            n_samples: integer
```

### Field details for `substudy_metadata`

For a dataset that is one results-view `dataset` value but many results-api files, whose
`metadata_file` describes those files rather than its traits (`open_targets_qtl`: one row
per project x tissue/cell type x quantification, with its sample size). results-api reads
the file only for the dataset's own `/v1/datasets` stats (`n_subdatasets`,
`n_samples_median`, `n_samples_range`), and leaves it out of the resource's phenotype
metadata: the search index, `/resource_metadata` and `/trait_name_mapping`, which would
otherwise offer each file as a phenotype of the resource. `build_phenotypes.py` has no
harmonizer for it, so it adds no `phenotypes_v` rows either. Unlike `collection`, it gives
the sub-studies no `datasets_v` rows: they are not `dataset` values of any results view.

### Field details for `on_request`

Set on a dataset that must never reach an answer nobody asked for. Three kinds carry it:
users' own sandbox custom GWAS runs, which are unreviewed analyses standing next to
release results; the FinnGen R12 sex-specific and recessive GWAS, which answer a
question about a model the user has to have asked for — a disease or variant question is
answered from the core release; and the FinnGen phenotype-PC GWAS, whose traits are axes
through every endpoint rather than anything a disease question is about. The
per-phenotype data endpoints already require the resource in the path, so the flag governs
the surfaces that do not: results-api leaves the dataset out of `/datasets` unless the
request filters on its resource, keeps its phenotypes out of `/search` unless the
request's `resources` parameter names the resource, and leaves the resource out of the
credible-set queries by variant, gene and region unless their `resources` parameter names
it — which matters only for a flagged dataset with a combined credible-set file. The flag gates a whole resource —
results-api refuses to start on a resource mixing flagged and unflagged datasets, since a
half-hidden resource would surface through the other half.

Two more consumers honour the flag. The BigQuery loader (genetics-results-db
`scripts/build_phenotypes.py`) emits no `datasets_v` and no `phenotypes_v` row for a
flagged entry — the two catalogues every SQL caller reads. A flagged dataset has no
results view either: SQL has no resource gate, so a table would reach an answer nobody
asked for. The chat backend learns which flagged resources a deployment serves by
asking results-api (`GET /datasets/on_request`), tells the kinds apart by
`data_type` (`gwas_sex_specific` / `gwas_recessive` are the model-specific releases,
`gwas_phenotype_pc` the phenotype-PC GWAS, anything else a custom GWAS release), and renders each kind's prompt section and tool
description hints from that answer alone: a deployment whose profile carries no flagged
dataset never mentions them.

### `data_type` enum

| Value | Description |
|-------|-------------|
| `gwas` | Genome-wide association study |
| `gwas_sex_specific` | GWAS run in females and males separately and meta-analysed: per-sex effects, the combined effect and a heterogeneity p-value per variant. Its own type because it says what a row carries, and because the chat backend tells the on-request kinds apart by type (see `on_request`) |
| `gwas_recessive` | GWAS under a recessive genotype model, served beside the additive test of the same variant. Its own type for the same reasons |
| `gwas_phenotype_pc` | GWAS of a principal component of the individuals x endpoints matrix. Its rows are ordinary GWAS rows (their `data_type` column reads `GWAS`); the type is its own because the trait is not a phenotype in the usual sense and because the chat backend tells the on-request kinds apart by type |
| `eqtl` | Expression QTL |
| `pqtl` | Protein QTL |
| `sqtl` | Splicing QTL |
| `caqtl` | Chromatin accessibility QTL |
| `asmqtl` | Allele-specific methylation QTL |
| `metaboqtl` | Metabolomics QTL |
| `mixed` | Multiple QTL types (collections) |
| `exome` | Exome variant-level results |
| `gene_based` | Gene-level burden test results |
| `expression` | Gene/protein expression levels |
| `chromatin_peaks` | Chromatin accessibility peaks |
| `open_chromatin` | Atlas of accessible/active chromatin regions by cell type/tissue |
| `variant_effect` | In-silico predicted variant effect on chromatin (e.g. ChromBPNet, FLARE) |
| `mpra` | Measured cis-regulatory allelic activity from a massively parallel reporter assay (MPRA) |
| `hla` | Classical HLA allele associations (association unit is an imputed HLA allele, not a variant) |
| `rcnv` | Rare-CNV dosage sensitivity: gene-level pHaplo/pTriplo scores, the per-phenotype DEL/DUP gene association statistics they were derived from, the disease-associated CNV segments of the same study, and its genome-wide sliding-window associations |
| `regulatory_elements` | Biosample-resolved regulatory element annotation keyed on an element registry rather than on a trait: element class and per-biosample activity, predicted enhancer-gene links, TF ChIP-seq binding and motif sites (ENCODE4). No trait and no association statistic |
| `gene_disease` | Gene-disease associations |
| `gene_constraint` | Gene-level mutational constraint (gnomAD LOEUF, pLI, missense and synonymous Z): one row per gene, no trait and no coordinates |
| `trait_embedding` | Sentence embeddings of the served trait names (one vector per distinct name, plus the model that made them): an index derived from the other datasets' phenotype metadata, not a source of results |

Disambiguating the chromatin-related data types (note `caqtl` is a measured QTL with `trait_type: quantitative`; the others — `chromatin_peaks`, `open_chromatin`, `variant_effect`, `mpra` — carry `trait_type: null`):

- `caqtl` -> the accessibility QTL (a measured variant-accessibility association).
- `chromatin_peaks` -> the single-cell peak-to-gene link product.
- `open_chromatin` -> an atlas of accessible/active regions; any gene links are secondary
  (via `target_gene`).
- `variant_effect` -> in-silico predicted effect of a variant on accessibility, not a
  measured QTL. Usually per cell-type context (some scores, e.g. FLARE, are pan-context
  with `cell_type` null).
- `mpra` -> *measured* cis-regulatory allelic activity from a reporter assay (emVar /
  active / log2Skew), per cell line plus a cross-line `meta` call. Distinct from
  `variant_effect` (in-silico prediction) and from `caqtl`/eQTL: MPRA reads out intrinsic
  reporter activity out of native chromatin context, not an endogenous QTL association.

`hla` is an association data type like `gwas` (it carries a real `trait_type`), but its
unit is an imputed classical HLA **allele** rather than a nucleotide variant, so its rows
carry `gene`/`allele` instead of `ref`/`alt` and never join to variant-keyed data on
chr/pos/ref/alt. Keep it separate from `gwas` for exactly that reason: a consumer that
assumes a variant key would silently mis-handle it.

`rcnv` is gene-keyed rather than variant-keyed: the association unit is a rare CNV
overlapping a gene, and what is stored is the per-gene dosage-sensitivity probability
(pHaplo/pTriplo) rather than a per-variant effect. It keeps a real `trait_type` because
the underlying CNV tests are case/control, but the rows carry no coordinates at all, so
they join to the rest of the schema on gene identifiers only.

### `trait_type` enum

| Value | Description |
|-------|-------------|
| `binary` | Case/control phenotypes |
| `quantitative` | Continuous phenotypes |
| `mixed` | Both binary and quantitative |
| `null` | Non-association data (expression, chromatin_peaks, open_chromatin, variant_effect, mpra, regulatory_elements, gene_disease, gene_constraint, trait_embedding) |

### Profile differences

The finngen and daly profiles mostly share identical dataset definitions and descriptions,
differing in `metadata_file` GCS paths, which point to different buckets. A dataset entry
may also exist in one profile only, while its files are staged into one bucket and not the
other:

- **finngen**: `gs://finngen-commons/results_api_data/...`
- **daly**: `gs://daly-genetics-results/...`

An entry may also carry a `metadata_file` in one profile and `null` in the other, when the
metadata has only been staged into one bucket. `metadata_file` and
`metadata_harmonizer` are set and cleared together, but the two halves fail differently, so
the rule is one-directional. A non-null `metadata_file` with a null `metadata_harmonizer`
is the loud half: `genetics-results-db`'s `build_phenotypes.py` reads every non-null
`metadata_file` before it checks the harmonizer, so a path that is not readable fails the
phenotype load for the entire profile. A null `metadata_file` with a non-null
`metadata_harmonizer` is the quiet half: nothing reads it, the load succeeds, and unless
the entry lists its `phenotypes` inline the dataset's trait codes simply stay unresolved in
`phenotypes_v` -- a silent no-op that looks configured.

The one deliberate both-null case is a dataset whose metadata is not a file at all: the
sandbox custom GWAS datasets (`finngen_custom_*`) are served by results-api straight from
the userresults bucket, where every run carries its own `metadata.json`. results-api's
profile config names the release and its catalog reads those files, so the API shows
stats, `/resource_metadata` rows and search entries for them with both fields null; db-api
holds none of that data, so the nulls keep its phenotype load from ever opening a path.
The rule stays: with a null `metadata_file` db-api resolves only what the entry lists
inline under `phenotypes`, and these entries list nothing.

The harmonizer names are not enumerated here: each is implemented twice, in results-api's
`metadata_harmonizer.py` and in `genetics-results-db`'s `build_phenotypes.py`
(`_PHENOTYPE_HARMONIZERS`), and a name only one of them knows is the quiet half above. A
harmonizer is per source *format*, not per dataset -- `pheweb` reads a pheweb-shaped
phenotype JSON whose items may be binary or quantitative (BRaVa), which is why it is separate
from `quantitative_pheweb`.

**Consumer**: results-api (`datasets` registry, dataset-to-resource mapping)

## How each service consumes the config

### genetics-results-api (results-api)

Reads `profiles.<active_profile>.datasets` to build:
1. The **dataset registry** dict keyed by `dataset_id` -- used for the `/datasets` endpoint
   and by product configs (credible_sets, coloc, summary_stats) that reference datasets
2. The **dataset-to-resource mapping** `dataset_to_resource` (`app/config/datasets.py`):
   each entry's `dataset` value(s) -> `(resource, version)`, used to attribute rows of shared
   files to a resource; where several entries share a value the first in registry order wins

The active profile is selected via `CONFIG_PROFILE` env var.

### genetics-results-db (db-api)

Reads profile-independent sections:
1. `resources` -> builds `_RESOURCE_METADATA` dict
2. `tables` -> builds `_TABLE_DESCRIPTIONS`, `_COLUMN_DESCRIPTIONS`, `_TABLE_EXAMPLES`, `_CATEGORICAL_COLUMNS`

`scripts/build_phenotypes.py` reads `profiles.<profile>.datasets` to build the `datasets` and
`phenotypes` tables, keyed on each entry's `dataset` value and cross-checked against the values
the live views carry.

### SQL view generation (build-time)

A generation script reads `dataset_to_resource_rules` to produce `CASE/WHEN` SQL
fragments used in BigQuery view definitions (`schemas/*.sql`).

## Relationship between resources and datasets

```
resource (1) <------- (*) dataset
   |                       |
   |  shared metadata:     |  per-profile:
   |  - label              |  - version
   |  - description        |  - description
   |  - aliases            |  - metadata_file (GCS path)
   |                       |  - author, publication_date, etc.
   |
   +-- used in BQ views as the `resource` column
   +-- derived from `dataset` column via mapping rules
```

A **resource** is a data source (e.g. "finngen", "ukbb"). Multiple **datasets** can
belong to the same resource (e.g. `finngen_gwas`, `finngen_pqtl`, `finngen_eqtl` all
map to resource `finngen`). The `dataset_to_resource_rules` define how raw dataset
column values in BigQuery are mapped to resource identifiers in SQL views.

### Resource ID reconciliation note

Mapping rules, resource definitions, dataset entries and results-api's per-profile
data-file configs all spell a resource the same way (`bipex2`, `schema2`,
`ibd_exome_2026`), so a `resource` value read from one surface is valid on every other.

## Dev environment

**"Dev environment" here means running the service processes on a workstation, and
nothing more.** There is no dev namespace, and no deployed service reads a dev BigQuery
dataset: `phewas-development` *is* production, and so is the daly `finngenie` cluster. The
suite runs three clusters in two projects (`docs/environments.md`, private internal repo); the `daly-staging`
cluster serves whatever its `bq_dataset` tfvar names, and with the key absent that is
`genetics_results` — the same dataset both `daly` and `finngen` production serve. The
rehearsal and local-dev datasets that do exist in each project are listed in
`docs/bigquery-dev-dataset.md` (private internal repo), "Which rehearsal datasets exist, per project".
A locally-run service reads a **live** `genetics_results` unless it is pointed elsewhere. To rehearse a BigQuery schema or view
change against a throwaway dataset instead, see `docs/bigquery-dev-dataset.md` (private internal repo) and
`scripts/bq-dev-dataset.sh`.

Each service repo (genetics-results-api, genetics-results-db) runs independently in
its own tmux window during local development. To keep them in sync with the canonical
`configs/datasets.yaml` from the suite repo:

**Syncing the config**

From the suite repo root, run:

```bash
./scripts/sync-datasets.sh
```

This copies `configs/datasets.yaml` to `../genetics-results-db/configs/datasets.yaml`
and `../genetics-results-api/configs/datasets.yaml`, creating the `configs/` directories
if needed. To reach the siblings' worktrees instead of their main checkouts, add
`--tree worktree` (see `--help`); `scripts/dev-stack.sh up` already does this for the tree
it starts, so the manual form is for a tree you are not running.

**How services load the config**

Each service reads datasets.yaml from the path in the `DATASETS_CONFIG_PATH` env var,
defaulting to `./configs/datasets.yaml` when unset.

**Gitignored local copy**

The local copy of datasets.yaml is gitignored in both `genetics-results-api` and
`genetics-results-db` and is never committed. `scripts/sync-datasets.sh` (or
deploy.sh calling it) places it for local dev only; it is never baked into a
deployed image. At runtime the ConfigMap generated from this repo's canonical
`configs/datasets.yaml` is authoritative, so a stale or missing local copy only
affects local dev. Committing the copies so CI could compare them against the
canonical version was once written down as the intent, but was never
implemented and would first require these repos to have CI at all.
