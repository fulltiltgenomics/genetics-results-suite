#!/usr/bin/env python3
"""Offline assertions about scripts/gen-sandbox-docs.py and what it produces.

Run: python3 scripts/test-sandbox-docs.py [--sdk-src DIR]
     (--sdk-src defaults to whatever gen-sandbox-docs.py resolves — never the
      staged sandbox/.sdk-src)
Exit 0 = pass, 1 = a property is broken, 2 = the harness could not run.

The property under test is not "the generator runs" — it is that the sandbox image's
schema documentation is DERIVED from configs/datasets.yaml rather than transcribed from
it. That distinction has no runtime symptom: a hardcoded rule produces a perfectly
healthy image whose /genetics/schema contradicts the canonical file, and the model
believes the image. So three things are checked separately:

  1. COVERAGE — every view in datasets.yaml gets a file, with every column and every
     worked example in it. A regex-based view list that failed open is exactly how a view
     goes missing, so the list here comes from yaml.safe_load, never from a pattern.
  2. THE RULES ARE IN THE CANONICAL FILE — the hard-won correctness rules named by
     the generator needs are asserted to be present *in datasets.yaml*, in a
     named field. If someone deletes the peak_to_gene warning from the YAML, this fails
     here rather than silently shipping an image that no longer carries it.
  3. THE GENERATOR DOES NOT KNOW THEM — the same rule text must NOT appear in
     gen-sandbox-docs.py, and mutating the YAML must move the generated output. Together
     these are what "generated, never transcribed" means operationally.

Why (3) matters right now rather than in principle: there is open
P1 that rewrites credible_sets_v's variant/chr guidance as soon as the clustering swap
runs. A transcribed copy would keep shipping the old rule and nothing would report it.
"""

import argparse
import ast
import builtins
import copy
import importlib.util
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import checks
from checks import case
from paths import DATASETS_YAML, SANDBOX_DIR, SCHEMA_DIR, SCRIPTS_DIR, STUBS_DIR

GENERATOR = os.path.join(SCRIPTS_DIR, "gen-sandbox-docs.py")
SUPERVISOR = os.path.join(SANDBOX_DIR, "supervisor.py")

try:
    import yaml
except ImportError:
    print("harness cannot run: PyYAML is missing (pip install pyyaml)", file=sys.stderr)
    sys.exit(2)


def _module_constants(path):
    """Module-level constants of a Python file, evaluated without importing it.

    Only assignments to a bare name whose right-hand side evaluates from `re` plus the names
    already bound above it, which is what a cap, a pattern or an error-type name is; anything
    else is skipped. Importing is not an option in either direction here — the supervisor
    module starts a server and lives in a different image from the client.
    """
    with open(path) as fh:
        tree = ast.parse(fh.read(), path)
    namespace = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            namespace[target.id] = eval(  # noqa: S307
                compile(ast.Expression(body=node.value), path, "eval"), {"re": re}, namespace
            )
        except Exception:
            continue
    return namespace


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_sandbox_docs", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The correctness rules, each located by the datasets.yaml
# field that must carry it and a phrase that must survive in that field. These strings are
# deliberately here and NOT in the generator: this file is the tripwire, the generator is
# the transport. A rule reworded in datasets.yaml fails here loudly, which is a request to
# re-read the new wording and update the marker — not to copy the rule into the generator.
RULES = [
    {
        "name": "peak_to_gene join warning",
        "table": "credible_sets_v",
        "field": ("description",),
        "markers": ["peak_to_gene_v", "peak_id = trait", "1 Mb"],
        "docs": ["credible_sets_v.md"],
    },
    {
        "name": "peak_to_gene join warning (from the other side)",
        "table": "peak_to_gene_v",
        "field": ("description",),
        "markers": ["peak_id = trait", "1 Mb"],
        "docs": ["peak_to_gene_v.md"],
    },
    {
        # was "chr alongside variant for partition pruning", pinning "partitioned by chr" and
        # "bytes-billed". That advice inverted when credible_sets was re-clustered: variant is
        # a stored clustering key now, so it prunes on its own and adding chr beside it
        # measured ~13.6% worse. The rule this protects is the new one.
        "name": "chr is optional beside variant, which clusters",
        "table": "credible_sets_v",
        "field": ("examples",),
        "markers": ["clustering key", "13.6"],
        "docs": ["credible_sets_v.md"],
    },
    {
        # the sandbox cap is checked against the partition-pruned estimate, so `gene =` alone
        # (the shape the first example used to ship) is refused on production data; the
        # description has to keep saying that chr is the predicate that lowers it
        "name": "gene burden needs the chr partition predicate",
        "table": "gene_burden_results_v",
        "field": ("description",),
        "markers": [
            "refused under the sandbox's per-query scan cap",
            "only a literal `chr = <n>` predicate lowers that",
            "derived from dataset in the view",
        ],
        "docs": ["gene_burden_results_v.md"],
    },
    {
        "name": "credible-set key is not cs_id alone",
        "table": "credible_sets_v",
        "field": ("columns", "cs_id"),
        "markers": [
            "(resource, dataset, trait, cell_type, cs_id)",
            "NOT unique on its own",
            # a plain equi-join on the key drops every GWAS row, cell_type being NULL there
            "IS NOT DISTINCT FROM",
        ],
        "docs": ["credible_sets_v.md"],
    },
    {
        # the only rule here whose absence returns a confident WRONG answer rather than an
        # error: (dataset, cs_id) matches every trait fine-mapped in the same region
        "name": "coloc_credsets_v join carries trait and cell type",
        "table": "coloc_credsets_v",
        "field": ("description",),
        "markers": ["trait_original", "IS NOT DISTINCT FROM", "is NOT a key"],
        "docs": ["coloc_credsets_v.md"],
    },
]


def _generator_code():
    """The generator with comments and docstrings removed.

    The anti-transcription checks below have to distinguish CODE that knows a view name
    from PROSE that explains why it must not. gen-sandbox-docs.py's own commentary names
    credible_sets_v and the SDK functions on purpose — deleting that explanation to keep a
    naive substring check green would be the wrong trade, so strip the parts that cannot
    affect the output and assert on the rest.
    """
    tree = ast.parse(open(GENERATOR).read())
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                and isinstance(first.value.value, str):
            body.pop(0)
            if not body:
                body.append(ast.Pass())
    return ast.unparse(tree)


_SCALAR_TYPES = {
    "BIGNUMERIC", "BOOL", "BYTES", "DATE", "DATETIME", "FLOAT64", "GEOGRAPHY", "INT64",
    "INTERVAL", "JSON", "NUMERIC", "STRING", "TIME", "TIMESTAMP",
}


def _valid_bq_type(text):
    """Is `text` spelled the way genetics_results.INFORMATION_SCHEMA.COLUMNS.data_type
    spells a type?

    Presence alone is not enough to be worth shipping. `column_types` is hand-copied out
    of a query result, and 'INT', 'float', 'array of int' or a pasted description are all
    things that would satisfy a non-empty check while telling the model something false —
    which is strictly worse than the missing type this field was added to fix. A grammar
    check is the strongest thing available offline; see the note on _column_types.
    """
    if not isinstance(text, str):
        return False
    text = text.strip()
    if text in _SCALAR_TYPES:
        return True
    for wrapper in ("ARRAY", "RANGE"):
        prefix = f"{wrapper}<"
        if text.startswith(prefix) and text.endswith(">"):
            return _valid_bq_type(text[len(prefix):-1])
    if text.startswith("STRUCT<") and text.endswith(">"):
        depth = 0
        fields, current = [], ""
        for char in text[len("STRUCT<"):-1]:
            if char == "<":
                depth += 1
            elif char == ">":
                depth -= 1
            if char == "," and depth == 0:
                fields.append(current)
                current = ""
            else:
                current += char
        fields.append(current)
        for field in fields:
            parts = field.strip().split(None, 1)
            if not parts or not _valid_bq_type(parts[-1]):
                return False
        return True
    # STRING(20), NUMERIC(38, 9) etc.
    head, _, tail = text.partition("(")
    if tail.endswith(")") and head.strip() in _SCALAR_TYPES:
        return all(part.strip().isdigit() for part in tail[:-1].split(","))
    return False


def _render_mutated(gen, mutated):
    """Render a modified copy of the config through the real generator.

    Written to a temp file rather than passed in memory because render_schema_docs takes a
    path; the canonical configs/datasets.yaml is never touched.
    """
    path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "gen-sandbox-docs-mutation.yaml")
    with open(path, "w") as fh:
        yaml.safe_dump(mutated, fh, allow_unicode=True)
    try:
        return gen.render_schema_docs(path)
    finally:
        os.remove(path)


def _field_text(table, field):
    """The YAML text a rule is supposed to live in. `examples` folds every example's
    description and SQL together, because which example carries a rule is an editorial
    choice this harness has no business pinning."""
    if field == ("examples",):
        return "\n".join(
            f"{e.get('description', '')}\n{e.get('sql', '')}" for e in table.get("examples") or []
        )
    node = table
    for key in field:
        node = node[key]
    return str(node)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk-src", default=None)
    args = parser.parse_args(argv)

    gen = _load_generator()
    with open(DATASETS_YAML) as fh:
        config = yaml.safe_load(fh)
    tables = config["tables"]
    generator_code = _generator_code()
    try:
        schema_files = gen.render_schema_docs(DATASETS_YAML)
    except SystemExit as exc:
        # the generator refuses to render an incomplete datasets.yaml (a column with no
        # column_types entry, an empty tables block). Report it as a named failure instead
        # of letting SystemExit escape as a bare message with no check name attached.
        print(f"  FAIL the generator can render configs/datasets.yaml: {exc}")
        print("sandbox docs checks: 1 failure(s)")
        return 1

    # resolved by the generator, so the harness and the thing it tests can never read
    # different SDKs — and neither falls back to the stale sandbox/.sdk-src a build left
    # behind
    sdk_src = gen.resolve_sdk_src(args.sdk_src)
    sdk_dir = sdk_src and gen.sdk_dir_for(sdk_src)
    if not sdk_dir or not os.path.isdir(sdk_dir):
        # exit 2, not a skip: the stub checks — including the only one that can catch a
        # stub documenting a function the SDK does not export — need the source, and a
        # green run that quietly covered only the schema half is how that gap ships. Same
        # convention as gen-sandbox-docs.py and scripts/test-network-policies.py.
        print(f"harness cannot run: {gen.sdk_src_error(sdk_src)}", file=sys.stderr)
        return 2
    if not args.sdk_src:
        print(f"SDK source: {sdk_src}", file=sys.stderr)

    @case("every view in datasets.yaml produces a schema file")
    def _coverage():
        """The one failure mode CLAUDE.md calls out by name: a view list that rots. The
        expected set is loaded from the YAML, so a view added there and forgotten here is
        impossible by construction; what this catches is the generator dropping one."""
        expected = {f"{name}.md" for name in tables}
        produced = set(schema_files) - {"README.md", gen.AVAILABILITY}
        assert produced == expected, (
            f"missing {sorted(expected - produced)}, unexpected {sorted(produced - expected)}"
        )
        assert len(expected) >= 15, f"only {len(expected)} views parsed out of datasets.yaml"

    @case("every column, enumerable column and worked example reaches its file")
    def _completeness():
        """categorical_columns is checked here too, and not only that the column name
        appears: `columns` already puts every name in the file, so a render_view that
        dropped the whole enumerable block would still pass on names alone. The scoping
        parent is what carries the information — 'the values of dataset are scoped by
        resource' is the difference between one SELECT DISTINCT and a wrong guess."""
        for name, table in tables.items():
            doc = schema_files[f"{name}.md"]
            for column in table["columns"]:
                assert f"`{column}`" in doc, f"{name}: column {column} missing"
            categorical = table.get("categorical_columns") or {}
            for column, parent in categorical.items():
                row = f"| `{column}` | {f'`{parent}`' if parent else '—'} |"
                assert row in doc, (
                    f"{name}: enumerable column {column} (scoped by {parent!r}) is not "
                    f"listed as {row!r}"
                )
            for example in table.get("examples") or []:
                first = str(example["sql"]).strip().splitlines()[0].strip()
                assert first in doc, f"{name}: example SQL missing ({first!r})"

    @case("every documented column carries a well-formed BigQuery type")
    def _column_types():
        """A column documented without its type is the
        defect this field exists to close — an agent writing SQL cannot tell an INT64
        chromosome from a string one, or an ARRAY that needs UNNEST from a scalar.

        Checked against configs/datasets.yaml, not the rendered doc, and in BOTH
        directions: a missing entry is a column the model gets no type for, an extra
        entry is a type for a column that no longer exists, which will be silently
        attached to the wrong thing the day that name comes back.

        WHY THE TYPE IS NOT COMPARED AGAINST LIVE BIGQUERY HERE. This harness gates
        scripts/build.sh on a build host with no BigQuery credentials, no network
        guarantee and no reason to grow either — every other check in it is a pure
        function of files in the repo. A live comparison would turn a docker build into
        something that fails when a service account rotates. The offline substitute is
        the grammar check: it cannot tell FLOAT64 from INT64, but it does reject
        everything that is not a type at all. Re-populating from
        `genetics_results.INFORMATION_SCHEMA.COLUMNS` is a step in
        docs/adding-datasets.md instead, where the person who changed a view is."""
        for name, table in tables.items():
            types = table.get("column_types")
            assert isinstance(types, dict) and types, (
                f"{name}: no `column_types:` block in configs/datasets.yaml. Populate it "
                "from genetics_results.INFORMATION_SCHEMA.COLUMNS (docs/adding-datasets.md)"
            )
            missing = [c for c in table["columns"] if c not in types]
            assert not missing, (
                f"{name}: no type for {missing} — every column in `columns:` needs one in "
                "`column_types:`"
            )
            extra = [c for c in types if c not in table["columns"]]
            assert not extra, (
                f"{name}: `column_types:` names {extra}, which `columns:` does not "
                "document — a stale type outlives the column it described"
            )
            malformed = {c: types[c] for c in table["columns"] if not _valid_bq_type(types[c])}
            assert not malformed, (
                f"{name}: not BigQuery type spellings: {malformed} — copy data_type "
                "verbatim from INFORMATION_SCHEMA.COLUMNS (e.g. INT64, ARRAY<STRING>)"
            )

    @case("the type of every column reaches its schema file")
    def _types_in_docs():
        """Names alone already appear in the file, so this asserts the whole rendered row
        prefix: a generator that emitted an empty type cell would pass a substring check
        on the column name and still show the model nothing."""
        for name, table in tables.items():
            doc = schema_files[f"{name}.md"]
            for column, type_name in table["column_types"].items():
                row = f"| `{column}` | `{type_name}` |"
                assert row in doc, f"{name}: {column} is not rendered with its type as {row!r}"

    @case("a type changed in datasets.yaml changes the generated output")
    def _type_mutation():
        view = sorted(tables)[0]
        column = next(iter(tables[view]["columns"]))
        mutated = copy.deepcopy(config)
        mutated["tables"][view]["column_types"][column] = "SENTINEL64"
        regenerated = _render_mutated(gen, mutated)
        assert f"| `{column}` | `SENTINEL64` |" in regenerated[f"{view}.md"], (
            f"changing tables.{view}.column_types.{column} did not change {view}.md — the "
            "generator is not reading the type from the canonical file"
        )

    @case("a column with no type is REFUSED, not rendered blank")
    def _missing_type_fails_closed():
        """The direction that matters. A guard that only proves the type shows up when it
        is present fails open: the failure mode is a column whose entry was never added,
        and a generator that quietly emitted `| chr |  |` would satisfy every other check
        in this file while shipping exactly the gap this check exists for. So delete an
        entry and require the generator to refuse."""
        view = sorted(tables)[0]
        column = next(iter(tables[view]["columns"]))
        for drop_whole_block in (False, True):
            mutated = copy.deepcopy(config)
            if drop_whole_block:
                del mutated["tables"][view]["column_types"]
            else:
                del mutated["tables"][view]["column_types"][column]
            try:
                _render_mutated(gen, mutated)
            except SystemExit:
                continue
            raise AssertionError(
                f"the generator rendered {view}.md with "
                + ("no column_types block" if drop_whole_block else f"no type for {column}")
                + " instead of refusing — the check fails open"
            )

    @case("the index lists every view with its summary")
    def _index():
        """Matched on the whole table row, not on a `(<view>.md)` link.

        The index carries no links any more: the same bytes are chat-backend's system
        prompt, where the per-view docs are inlined right below and a link is an
        invitation to fetch something the model already has. So the row is what has to
        be there — and asserting the summary cell too is what keeps the map derived from
        `summary:` rather than from anything the generator could invent."""
        index = schema_files["README.md"]
        for name, table in tables.items():
            summary = " ".join(str(table.get("summary") or "").split())
            assert summary, (
                f"{name}: no `summary:` in configs/datasets.yaml — the index row has "
                "nothing to say about the view (docs/adding-datasets.md)"
            )
            row = f"| `{name}` | {summary} |"
            assert row in index, f"{name} is not listed in README.md as {row!r}"

    @case("a view with no summary is REFUSED, not rendered blank")
    def _missing_summary_fails_closed():
        """Same direction as the column-type check above: the failure mode is a view
        added without a summary, and an index row reading `| `x_v` |  |` would pass a
        name-only check while telling the model nothing about the view."""
        view = sorted(tables)[0]
        mutated = copy.deepcopy(config)
        del mutated["tables"][view]["summary"]
        try:
            _render_mutated(gen, mutated)
        except SystemExit:
            return
        raise AssertionError(
            f"the generator rendered README.md with no summary for {view} instead of "
            "refusing — the check fails open"
        )

    # rendered here rather than beside the stub cases: the leak scan below covers the stubs
    # too, as filter_stubs leaves them for each profile — a deployment is shipped the filtered
    # tree, so a gated function's docstring may name the views it is gated with
    stub_files = gen.render_stubs(sdk_dir, sorted(config.get("profiles") or {}))

    def _name_patterns(view):
        """The view's name and its base-table stem (`x_v` -> `x`), case-insensitively: prose
        naming the underlying table discloses the view as surely as the view name does."""
        names = {view, view[:-2] if view.endswith("_v") else view}
        return [re.compile(rf"\b{re.escape(n)}\b", re.IGNORECASE) for n in names]

    def _named_in(files, view):
        patterns = _name_patterns(view)
        return sorted(n for n, c in files.items() if any(p.search(c) for p in patterns))

    def _others(view):
        """Every generated file but the view's own and the index, stubs included."""
        out = {n: c for n, c in schema_files.items() if n not in (f"{view}.md", "README.md")}
        out.update({f"stubs/{n}": c for n, c in stub_files.items()})
        return out

    def _gated_mutant(cross_referenced=False):
        """datasets.yaml gating one existing view to one profile, because the canonical file
        may gate none and a filter exercised on an empty map proves nothing. By default the
        view is one no other generated file mentions, so the run must come out clean; with
        `cross_referenced` it is one another file DOES mention, and the scan must catch it.
        Returns the mutant, the view, the profile it is gated to and the referring files."""
        profiles = sorted(config.get("profiles") or {})
        assert len(profiles) >= 2, f"need two profiles to gate between, have {profiles}"
        for view in sorted(tables):
            referrers = _named_in(_others(view), view)
            if bool(referrers) == cross_referenced:
                mutated = copy.deepcopy(config)
                mutated["tables"][view]["profiles"] = [profiles[0]]
                return mutated, view, profiles[0], referrers
        raise AssertionError(f"no view to gate with cross_referenced={cross_referenced}")

    def _expected_availability(cfg):
        return {
            "profiles": sorted(cfg.get("profiles") or {}),
            "views": {
                n: sorted(set(t["profiles"])) for n, t in cfg["tables"].items() if "profiles" in t
            },
        }

    @case("_availability.json matches the profiles keys in datasets.yaml")
    def _availability_matches_yaml():
        """Checked on the canonical file and on a mutant that gates a view, since the
        canonical file may gate none and an always-empty `views` would pass on its own."""
        assert json.loads(schema_files[gen.AVAILABILITY]) == _expected_availability(config)
        mutated, view, _, _ = _gated_mutant()
        produced = json.loads(_render_mutated(gen, mutated)[gen.AVAILABILITY])
        assert produced == _expected_availability(mutated), produced
        assert view in produced["views"], f"gating {view} did not reach _availability.json"

    def _hidden_for(cfg, files, profile):
        views = json.loads(files[gen.AVAILABILITY])["views"]
        known = profile in (cfg.get("profiles") or {})
        return {v for v, allowed in views.items() if not known or profile not in allowed}

    def _leaks(cfg, files):
        """{(profile, hidden view): files that still name it}, over every known profile plus
        None and an unknown name (which must fail closed), the profile's filtered stubs included. Also asserts the
        filter keeps every visible view's file and README row, so dropping everything fails."""
        found = {}
        for profile in [*sorted(cfg.get("profiles") or {}), None, "no-such-profile"]:
            shown = gen.filter_schema_docs(files, profile)
            hidden = _hidden_for(cfg, files, profile)
            stubs = gen.filter_stubs(stub_files, profile)
            scanned = {**shown, **{f"stubs/{n}": c for n, c in stubs.items()}}
            for view in hidden:
                named = _named_in(scanned, view)
                if named:
                    found[(profile, view)] = named
            visible = set(cfg["tables"]) - hidden
            missing = sorted(v for v in visible if f"{v}.md" not in shown)
            assert not missing, f"profile {profile!r}: visible views dropped: {missing}"
            unlisted = sorted(v for v in visible if f"| `{v}` |" not in shown["README.md"])
            assert not unlisted, f"profile {profile!r}: README lost rows for {unlisted}"
        return found

    @case("no file a profile is shown names a view hidden from it")
    def _filter_hides_gated_views():
        """README and the profile's filtered stubs included. Run on the canonical file and on a
        mutant gating an unreferenced view, both of which must be clean, and on one gating a
        view another file mentions, where the scan must report that mention."""
        leaks = _leaks(config, schema_files)
        assert not leaks, f"hidden views still named: {leaks}"

        mutated, view, allowed, _ = _gated_mutant()
        files = _render_mutated(gen, mutated)
        leaks = _leaks(mutated, files)
        assert not leaks, f"hidden views still named: {leaks}"
        assert view not in _hidden_for(mutated, files, allowed)
        assert all(view in _hidden_for(mutated, files, p) for p in (None, "no-such-profile")), (
            f"{view} is not hidden from an unset or unknown profile"
        )

        mutated, view, allowed, referrers = _gated_mutant(cross_referenced=True)
        leaks = _leaks(mutated, _render_mutated(gen, mutated))
        reported = {n for (p, v), named in leaks.items() if v == view and p != allowed
                    for n in named}
        assert set(referrers) <= reported, (
            f"{view} is named in {referrers}, which stay visible when it is gated away, but "
            f"the leak scan reported only {sorted(reported)}"
        )

    @case("the stubs' _availability.json is the SDK's own gating table")
    def _stub_availability():
        """The stub tree is filtered by the table sdk/__init__.py reads at import, copied
        into the json at generation so the filter needs no SDK source. Every gated name
        must be an exported function and every profile a known one, else the generator
        refuses rather than filtering against a name nothing binds."""
        init_tree = ast.parse(open(os.path.join(sdk_dir, "__init__.py")).read())
        produced = json.loads(stub_files[gen.AVAILABILITY])
        assert produced == {
            "profiles": sorted(config.get("profiles") or {}),
            "functions": gen._profile_gated(init_tree),
        }, produced
        assert set(produced["functions"]) <= set(gen._exported_functions(init_tree))

    def _stub_defs(content):
        return {
            n.name for n in ast.walk(ast.parse(content))
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _stub_leaks(files):
        """{(profile, hidden function): stub files that still name it}, over every known
        profile plus None and an unknown name (which must fail closed). Also asserts the
        filter keeps every visible function's def in both stubs, so dropping everything
        fails, that the json itself is dropped (it names the gated functions), and that an
        analysis-surface stub is its unfiltered text minus exactly the top-level defs whose
        own text names a hidden function — no other def and no other line."""
        availability = json.loads(files[gen.AVAILABILITY])
        init_tree = ast.parse(open(os.path.join(sdk_dir, "__init__.py")).read())
        exported = set(gen._exported_functions(init_tree))
        found = {}
        for profile in [*availability["profiles"], None, "no-such-profile"]:
            shown = gen.filter_stubs(files, profile)
            assert gen.AVAILABILITY not in shown, f"profile {profile!r}: the json shipped"
            hidden = set(gen.hidden_functions(availability, profile))
            for name in sorted(hidden):
                pattern = re.compile(rf"\b{re.escape(name)}\b")
                named = sorted(n for n, c in shown.items() if pattern.search(c))
                if named:
                    found[(profile, name)] = named
            for stub in ("genetics.pyi", "client.pyi"):
                defs = _stub_defs(shown[stub])
                missing = sorted((exported - hidden) - defs)
                assert not missing, f"profile {profile!r}: {stub} lost visible functions {missing}"
                assert not (defs & hidden), f"profile {profile!r}: {stub} still defines {defs & hidden}"
            for stub in files:
                if stub in ("genetics.pyi", "client.pyi", gen.AVAILABILITY):
                    continue
                lines = files[stub].splitlines(keepends=True)
                cut = set()
                for node in ast.parse(files[stub]).body:
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    own = "".join(lines[node.lineno - 1:node.end_lineno])
                    if not any(re.search(rf"\b{re.escape(n)}\b", own) for n in hidden):
                        continue
                    end = node.end_lineno
                    # the blank line that separated the def from the next goes with it
                    if end < len(lines) and not lines[end].strip():
                        end += 1
                    cut.update(range(node.lineno - 1, end))
                expected = "".join(line for i, line in enumerate(lines) if i not in cut)
                assert shown[stub] == expected, (
                    f"profile {profile!r}: {stub} is not its unfiltered text minus exactly "
                    "the top-level defs that name a hidden function"
                )
        return found

    @case("no stub a profile is shown names a function hidden from it")
    def _filter_hides_gated_functions():
        """Run on the real table and on a mutant gating one ungated exported function to
        one profile, since a table that happens to be empty would prove nothing."""
        leaks = _stub_leaks(stub_files)
        assert not leaks, f"hidden functions still named: {leaks}"
        availability = json.loads(stub_files[gen.AVAILABILITY])
        init_tree = ast.parse(open(os.path.join(sdk_dir, "__init__.py")).read())
        victim = next(
            n for n in gen._exported_functions(init_tree)
            if n not in availability["functions"]
            and not any(
                re.search(rf"\b{re.escape(n)}\b", c)
                for f, c in stub_files.items()
                if f not in ("genetics.pyi", "client.pyi", gen.AVAILABILITY)
            )
        )
        mutated = dict(stub_files)
        mutated[gen.AVAILABILITY] = gen.render_stub_availability(
            availability["profiles"],
            {**availability["functions"], victim: [availability["profiles"][0]]},
        )
        hidden_from = availability["profiles"][1:] + [None, "no-such-profile"]
        shown = gen.filter_stubs(mutated, hidden_from[0])
        assert victim not in _stub_defs(shown["genetics.pyi"]), f"{victim} survived the filter"
        assert victim in _stub_defs(gen.filter_stubs(mutated, availability["profiles"][0])["genetics.pyi"])
        # the victim's def is gone by construction, and other defs' docstrings may still cite
        # it as an example — only the real table's run above holds prose mentions to zero
        leaks = {k: v for k, v in _stub_leaks(mutated).items() if k[1] != victim}
        assert not leaks, f"gating {victim} disturbed another function: {leaks}"

    @case("an unknown profile name or an empty profiles list is REFUSED")
    def _bad_profiles_refused():
        view = sorted(tables)[0]
        for bad in (["no-such-profile"], [], "daly"):
            mutated = copy.deepcopy(config)
            mutated["tables"][view]["profiles"] = bad
            try:
                _render_mutated(gen, mutated)
            except SystemExit:
                continue
            raise AssertionError(
                f"tables.{view}.profiles: {bad!r} was rendered instead of refused"
            )

    @case("the correctness rules are present in configs/datasets.yaml")
    def _rules_in_yaml():
        """Asserted against the canonical file, not the generated output: the generated
        output cannot be right if the source no longer says it."""
        for rule in RULES:
            text = _field_text(tables[rule["table"]], rule["field"])
            for marker in rule["markers"]:
                assert marker in text, (
                    f"{rule['name']}: {marker!r} is no longer in "
                    f"tables.{rule['table']}.{'.'.join(rule['field'])} — the rule left the "
                    "canonical file, or was reworded (update the marker here after reading it)"
                )

    @case("the correctness rules reach the right schema files")
    def _rules_in_docs():
        for rule in RULES:
            for doc_name in rule["docs"]:
                doc = schema_files[doc_name]
                for marker in rule["markers"]:
                    assert marker in doc, f"{rule['name']}: {marker!r} missing from {doc_name}"

    @case("the generator does not contain the rule text (generated, not transcribed)")
    def _not_hardcoded():
        """If any rule phrase appears in the generator, the rule has been copied and
        datasets.yaml is no longer the source. Also checks the table and column names, so
        a generator that special-cases credible_sets_v to append prose fails here too."""
        for rule in RULES:
            for marker in rule["markers"]:
                assert marker not in generator_code, (
                    f"{rule['name']}: {marker!r} is hardcoded in gen-sandbox-docs.py; it "
                    "must be read from configs/datasets.yaml at generation time"
                )
        for name in tables:
            assert name not in generator_code, (
                f"the generator names the view {name} — view-specific handling defeats "
                "the point; every view must be rendered by the same code path"
            )

    @case("a rule changed in datasets.yaml changes the generated output")
    def _mutation():
        """The positive half of the check above: absence of the text in the generator does
        not prove the generator reads it. Mutating the YAML must move the output."""
        for rule in RULES:
            mutated = copy.deepcopy(config)
            table = mutated["tables"][rule["table"]]
            # alphanumeric only: the generator wraps prose with textwrap.fill, which breaks on
            # hyphens and underscores, so a punctuated sentinel lands split across two lines
            # and the `in` check below misses it — reporting "the generator is not reading
            # that field" about a generator that is. Whether it breaks depends on where the
            # wrap happens to fall, so editing an unrelated sentence can trip it.
            sentinel = "SENTINEL" + (rule["table"] + "".join(rule["field"])).replace("_", "")
            if rule["field"] == ("examples",):
                table["examples"][0]["description"] += " " + sentinel
            else:
                node = table
                for key in rule["field"][:-1]:
                    node = node[key]
                node[rule["field"][-1]] = str(node[rule["field"][-1]]) + " " + sentinel

            regenerated = _render_mutated(gen, mutated)
            doc_name = rule["docs"][0]
            assert sentinel in regenerated[doc_name], (
                f"{rule['name']}: mutating tables.{rule['table']}."
                f"{'.'.join(rule['field'])} did not change {doc_name} — the generator is "
                "not reading that field"
            )
            assert regenerated[doc_name] != schema_files[doc_name], "output identical after mutation"

    @case("no placeholders survive and neither directory is empty")
    def _placeholders():
        """The build gate: the build refuses while
        PLACEHOLDER files are staged, and an empty directory would satisfy that check
        while shipping nothing."""
        for directory, suffix in ((SCHEMA_DIR, ".md"), (STUBS_DIR, ".pyi")):
            assert os.path.isdir(directory), f"{directory} does not exist"
            entries = os.listdir(directory)
            assert not [e for e in entries if e.startswith("PLACEHOLDER")], (
                f"placeholders still in {directory}: {entries}"
            )
            assert [e for e in entries if e.endswith(suffix)], f"{directory} is empty"

    @case("the committed schema files match a fresh generation")
    def _schema_fresh():
        for name, content in schema_files.items():
            path = os.path.join(SCHEMA_DIR, name)
            assert os.path.exists(path), f"{name} not committed — run scripts/gen-sandbox-docs.py"
            assert open(path).read() == content, (
                f"{name} differs from a fresh generation — run scripts/gen-sandbox-docs.py"
            )

    @case("stubs cover exactly the SDK's exported surface")
    def _stub_surface():
        """The image is pruned to the SDK's import closure
        and asserts EQUALITY with an allow-list. Documenting a function the package
        does not export, or missing one it does, is the same class of error.

        EQUALITY, not containment: a stub is the only description of the SDK the
        sandbox agent gets, so an extra name in it is a function the model will call
        and the interpreter will not find. Beyond _FUNCTIONS the stub may carry the
        helpers sdk/__init__.py both defines and lists in `__all__`, and client.py's
        region parser — all read out of the source here, so a name the generator invented
        is still a failure while a helper the SDK really exported is not. A public-looking
        helper that `__all__` does not name reaches no stub, and so gets reviewed before it
        becomes something the model is told to call."""
        init_tree = ast.parse(open(os.path.join(sdk_dir, "__init__.py")).read())
        exported = gen._exported_functions(init_tree)
        allowed_extra = {n for n in gen._defs(init_tree) if n in gen._init_exports(init_tree)}
        allowed_extra.add("parse_region")
        stub_tree = ast.parse(stub_files["genetics.pyi"])
        stubbed = {n.name for n in stub_tree.body if isinstance(n, ast.FunctionDef)}
        assert stubbed == set(exported) | allowed_extra, (
            f"not stubbed: {sorted(set(exported) - stubbed)}; "
            f"stubbed but not exported: {sorted(stubbed - set(exported) - allowed_extra)}"
        )
        client_tree = ast.parse(stub_files["client.pyi"])
        cls = next(n for n in client_tree.body if isinstance(n, ast.ClassDef))
        methods = {
            n.name
            for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        source_methods = {
            n.name
            for n in next(
                c
                for c in ast.parse(open(os.path.join(sdk_dir, "client.py")).read()).body
                if isinstance(c, ast.ClassDef) and c.name == "GeneticsClient"
            ).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (not n.name.startswith("_") or n.name == "__init__")
        }
        assert methods == source_methods, (
            f"missing from the stub: {sorted(source_methods - methods)}; "
            f"in the stub but not on GeneticsClient: {sorted(methods - source_methods)}"
        )
        assert set(exported) <= methods, (
            f"exported but not on GeneticsClient in the stub: {sorted(set(exported) - methods)}"
        )
        private = {n for n in methods if n.startswith("_") and n != "__init__"}
        assert not private, f"private methods leaked into the stub: {sorted(private)}"

    def _sdk_tree(name):
        return ast.parse(open(os.path.join(sdk_dir, f"{name}.py")).read())

    def _sibling_imports(tree):
        """(sibling module, imported name, bound name) for each `from genetics_mcp_server.sdk.X import ...`."""
        prefix = "genetics_mcp_server.sdk."
        return [
            (n.module[len(prefix):], a.name, a.asname or a.name)
            for n in tree.body
            if isinstance(n, ast.ImportFrom) and (n.module or "").startswith(prefix)
            for a in n.names
        ]

    def _all_literal(tree):
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets
            ):
                return n.value.elts
        raise AssertionError("no __all__")

    def _sibling_all(tree):
        names = []
        for e in _all_literal(tree):
            if isinstance(e, ast.Starred):
                mods = [m for m, nm, b in _sibling_imports(tree) if nm == "__all__" and b == e.value.id]
                assert mods, f"*{e.value.id} is not a sibling's __all__"
                names += [ast.literal_eval(x) for x in _all_literal(_sdk_tree(mods[0]))]
            else:
                names.append(ast.literal_eval(e))
        return names

    def _sibling_defined(tree):
        kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        defined = {n.name for n in tree.body if isinstance(n, kinds)}
        for mod, name, bound in _sibling_imports(tree):
            if name != "__all__" and any(
                isinstance(n, kinds) and n.name == name for n in _sdk_tree(mod).body
            ):
                defined.add(bound)
        return defined

    @case("each analysis-surface stub covers exactly what its sdk module exports")
    def _surface_stub_surfaces():
        """Same equality, for the modules that are not client wrappers (gen.SURFACE_MODULES).
        They have no GeneticsClient to be checked against, so `__all__` is what each is
        held to — and it has to be held to something, because a stub is the only
        description of these functions a script's author gets: a name here the interpreter
        does not have is a call that fails inside the sandbox, and one missing is a
        standard figure or fit nobody knows exists and everybody rederives by hand."""
        for module in gen.SURFACE_MODULES:
            source = os.path.join(sdk_dir, f"{module}.py")
            assert os.path.isfile(source), f"{source} is missing"
            tree = ast.parse(open(source).read())
            exported = set(_sibling_all(tree))
            stubbed = {
                n.name
                for n in ast.parse(stub_files[f"{module}.pyi"]).body
                if isinstance(n, (ast.FunctionDef, ast.ClassDef))
            }
            assert stubbed == exported, (
                f"{module}: not stubbed: {sorted(exported - stubbed)}; "
                f"stubbed but not exported: {sorted(stubbed - exported)}"
            )
            # defined there, or re-exported from a sibling SDK module that defines it
            defined = _sibling_defined(tree)
            assert exported <= defined, (
                f"__all__ names functions sdk/{module}.py does not define or re-export: "
                f"{sorted(exported - defined)}"
            )
            private = {n for n in stubbed if n.startswith("_")}
            assert not private, f"{module}: private helpers leaked into the stub: {sorted(private)}"

    @case("every stub is valid Python")
    def _stub_syntax():
        for name, content in stub_files.items():
            try:
                ast.parse(content)
            except SyntaxError as exc:
                raise AssertionError(f"{name}: {exc}") from None

    @case("every default a stub signature names is defined in that stub")
    def _stub_defaults_resolve():
        """A stub is not importable and the real package sits in /opt/venv, so a default
        spelled as a bare name is only useful if the same file says what it is. Asserted
        over the shipped text rather than over the generator, because the reader's
        question — what does this argument default to — is answered from the file alone."""
        for name, content in stub_files.items():
            tree = ast.parse(content)
            defined = set(dir(builtins))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defined.add(node.id)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        defined.add((alias.asname or alias.name).split(".")[0])
            funcs = [
                n
                for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            missing = sorted(gen._default_names(funcs) - defined)
            assert not missing, (
                f"{name}: signature defaults name {missing}, which the file never defines"
            )

    @case("stub signatures track the SDK source rather than a copy")
    def _stub_derived():
        """Same property as the schema rules: rename an argument in the SDK and the
        stub must follow. Nothing about the surface may be spelled out here."""
        client_src = open(os.path.join(sdk_dir, "client.py")).read()
        assert "credible_sets" not in generator_code, (
            "the generator names an SDK function; the surface must come from _FUNCTIONS"
        )
        for token in ("qtl_gene", "leads_only", "GeneticsUsageError"):
            assert token in client_src or token in open(
                os.path.join(sdk_dir, "errors.py")
            ).read(), f"{token} vanished from the SDK — update this check"
            assert any(token in c for c in stub_files.values()), (
                f"{token} is in the SDK source but in no stub"
            )

    @case("the committed stubs match a fresh generation")
    def _stubs_fresh():
        for name, content in stub_files.items():
            path = os.path.join(STUBS_DIR, name)
            assert os.path.exists(path), f"{name} not committed"
            assert open(path).read() == content, (
                f"{name} differs from a fresh generation — run scripts/gen-sandbox-docs.py"
            )

    @case("the sandbox client mirrors the supervisor's input caps and rules")
    def _client_mirrors_supervisor():
        """The two ends cannot share a module — different repos, different images — so
        chat-backend's SandboxClient re-declares every input cap as a literal, and
        docs/code-execution-security.md states the agreement as a property. Nothing enforced
        it: a number changed on one side produces a request the other refuses, and the only
        thing that would notice is a drift warning in a log after a user's call has failed.
        This is the cross-repo gate for it, in the harness that already reaches into a
        genetics-mcp-server checkout."""
        client_path = os.path.join(os.path.dirname(sdk_dir), "sandbox_client.py")
        assert os.path.isfile(client_path), (
            f"no sandbox_client.py in the resolved checkout ({client_path})"
        )
        client = _module_constants(client_path)
        supervisor = _module_constants(SUPERVISOR)
        drift = []
        for ours_name, theirs_name in (
            ("MAX_INPUT_BYTES", "MAX_INPUT_BYTES"),
            ("MAX_INPUTS_TOTAL_BYTES", "MAX_INPUTS_TOTAL_BYTES"),
            ("MAX_INPUTS", "MAX_INPUTS"),
            ("MAX_BODY_BYTES", "MAX_BODY_BYTES"),
            ("INPUT_NAME_PATTERN", "INPUT_NAME_RE"),
            ("INPUT_CONTENT_TYPE_PATTERN", "INPUT_CONTENT_TYPE_RE"),
            ("ERROR_INPUTS_TOO_LARGE", "ERR_INPUTS_TOO_LARGE"),
        ):
            assert ours_name in client, f"sandbox_client.py no longer defines {ours_name}"
            assert theirs_name in supervisor, (
                f"sandbox/supervisor.py no longer defines {theirs_name}"
            )
            ours, theirs = client[ours_name], supervisor[theirs_name]
            ours = ours.pattern if isinstance(ours, re.Pattern) else ours
            theirs = theirs.pattern if isinstance(theirs, re.Pattern) else theirs
            if ours == theirs:
                continue
            if isinstance(ours, int) and isinstance(theirs, int):
                direction = (
                    "the client accepts more than the supervisor allows, so requests it "
                    "should have refused locally come back 413"
                    if ours > theirs
                    else "the client refuses requests the supervisor would have accepted"
                )
            else:
                direction = "the two ends disagree about the rule itself"
            drift.append(
                f"{ours_name}={ours!r} in sandbox_client.py but {theirs_name}={theirs!r} in "
                f"sandbox/supervisor.py — {direction}"
            )
        assert not drift, "; ".join(drift)

    @case("the SDK source is never resolved to the staged sandbox/.sdk-src")
    def _never_the_staged_copy():
        """build.sh stages sandbox/.sdk-src and deletes it on
        an EXIT trap, so a copy found on disk means an interrupted build — the old default
        was reachable only when it was already stale, and regenerating from it rewrites
        stubs that ship inside the image. Simulate a leftover and assert it is not chosen."""
        staged = gen.STAGED_SDK_SRC
        planted = os.path.join(staged, "src", "genetics_mcp_server", "sdk")
        pre_existing = os.path.isdir(staged)
        if not pre_existing:
            os.makedirs(planted, exist_ok=True)
        try:
            env = {k: os.environ.pop(k) for k in ("GENETICS_SDK_SRC", "MCP_SERVER_DIR")
                   if k in os.environ}
            try:
                resolved = gen.resolve_sdk_src(None)
            finally:
                os.environ.update(env)
            assert resolved is None or os.path.abspath(resolved) != os.path.abspath(staged), (
                f"resolve_sdk_src fell back to the staged copy {staged}"
            )
        finally:
            if not pre_existing:
                shutil.rmtree(staged, ignore_errors=True)

    print(f"sandbox docs checks: {len(checks.FAILURES)} failure(s)")
    return 1 if checks.FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
