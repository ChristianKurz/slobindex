"""Guard the workflow files: GitHub refuses the whole file over what YAML tolerates.

A duplicate key is the trap that matters. `yaml.safe_load` accepts it (last wins), so a
workflow looked fine locally while GitHub created **zero jobs** and reported the run as
failed with the file path as its name. That is silent breakage of every check in the
repo, so it gets a test.
"""

from __future__ import annotations

import ast
import glob
import os
import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "*.yml")))


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys, like GitHub's parser."""


def _no_duplicates(loader, node, deep=False):
    seen = set()
    for key_node, _value in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ValueError("duplicate key %r" % (key,))
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def _load(path):
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=_StrictLoader)


def test_there_are_workflows_to_check():
    assert len(WORKFLOWS) >= 4


@pytest.mark.parametrize("path", WORKFLOWS, ids=[os.path.basename(p) for p in WORKFLOWS])
def test_workflow_parses_with_no_duplicate_keys(path):
    doc = _load(path)
    assert isinstance(doc, dict), "a workflow must be a mapping"
    assert "jobs" in doc and doc["jobs"], "a workflow needs at least one job"


@pytest.mark.parametrize("path", WORKFLOWS, ids=[os.path.basename(p) for p in WORKFLOWS])
def test_workflow_declares_least_privilege_permissions(path):
    """Without this the token inherits the repository default, which may be write-all."""
    doc = _load(path)
    assert doc.get("permissions"), "%s has no permissions block" % os.path.basename(path)


@pytest.mark.parametrize("path", WORKFLOWS, ids=[os.path.basename(p) for p in WORKFLOWS])
def test_setup_uv_steps_pin_a_version(path):
    """Unpinned, the action asks the GitHub API for "latest" and fails the job on a blip."""
    doc = _load(path)
    found = 0
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            if not uses.startswith("astral-sh/setup-uv"):
                continue
            found += 1
            assert step.get("with", {}).get("version"), \
                "%s: setup-uv step without an explicit version" % os.path.basename(path)
    # no assertion on found: most workflows do not use uv


@pytest.mark.parametrize("path", WORKFLOWS, ids=[os.path.basename(p) for p in WORKFLOWS])
def test_third_party_actions_are_pinned_to_a_commit(path):
    """A floating tag can be repointed at new code without a release."""
    doc = _load(path)
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            if not uses or uses.startswith("./"):
                continue
            owner, _, ref = uses.partition("@")
            if owner.startswith("actions/"):
                continue                      # first-party, major tag is accepted
            assert len(ref.split("#")[0].strip()) == 40, \
                "%s: %s is not pinned to a commit SHA" % (os.path.basename(path), uses)


def test_the_two_corpus_files_are_published_as_separate_artifacts():
    """They are refreshed on different schedules, so they must be downloadable apart.

    One artifact containing both would force a monthly text update to re-download the
    index as well — which is 81 % of the corpus and does not change.
    """
    import os

    path = [p for p in WORKFLOWS if os.path.basename(p) == "build-corpus.yml"][0]
    doc = _load(path)
    uploads = [s for s in doc["jobs"]["merge"]["steps"]
               if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    names = [s["with"]["name"] for s in uploads]
    paths = [" ".join(s["with"]["path"]) if isinstance(s["with"]["path"], list) else s["with"]["path"]
             for s in uploads]
    assert any(n.endswith("-index") for n in names), names
    assert any(n.endswith("-text") for n in names), names
    # and each carries only its own file
    idx = [p for n, p in zip(names, paths, strict=True) if n.endswith("-index")][0]
    txt = [p for n, p in zip(names, paths, strict=True) if n.endswith("-text")][0]
    assert ".db.zst" in idx and "-text.db" not in idx
    assert "-text.db" in txt and ".db.zst" not in txt
    # neither re-deflates already-compressed data
    for s in uploads:
        assert s["with"]["compression-level"] == 0, s["with"]["name"]


def test_pageviews_are_decompressed_in_parallel_and_filtered_once():
    """Decompression is the entire cost of the pageviews stage, and it parallelises.

    Measured: 56 MB/s on one core for the 3.86 GB file (13.6 min), ~1 MB blocks, and the
    row filter runs at 1.2 M rows/s. So the win is pbzip2 over the cores and ONE pass
    filtering every language, not one process per language.
    """
    import os

    path = [p for p in WORKFLOWS if os.path.basename(p) == "build-corpus.yml"][0]
    doc = _load(path)
    steps = {s.get("name"): s for s in doc["jobs"]["plan"]["steps"]}
    assert "Install pbzip2" in steps, "without it the stage runs on one core"
    run = steps["Fetch pageviews"]["run"]
    assert "pbzip2 -dc" in run              # parallel decompression
    # attached, not "-p N": pbzip2 1.1.13 rejects a detached argument
    assert '-p"$(nproc)"' in run            # ... on every core
    assert "--stdin" in run                 # our filter reads decompressed bytes
    assert "--langs \"$langs\"" in run      # one pass for all languages
    assert "--print-url" in run             # the URL is built in one place


def _step(job, prefix):
    doc = _load(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "build-corpus.yml"))
    for s in doc["jobs"][job]["steps"]:
        if (s.get("name") or "").startswith(prefix):
            return s.get("run", "")
    raise AssertionError("no step %r in job %r" % (prefix, job))


def test_the_volume_build_only_builds_its_own_shard():
    """The smoke script once got pasted here, so every shard wrote the same smoke part.

    It also overrode `--db`, so 36 minutes of work per shard went to a file nobody would
    upload, and the job failed in a merge it had no business running.
    """
    run = _step("volume", "Build volume shard")
    assert "merge_corpus" not in run, "the volume job must not merge; the merge job does"
    assert "smoke" not in run, "the smoke corpus belongs to the smoke job"
    # it must build into its own per-shard path
    assert "--db $db" in run
    assert "corpus-part-$LANG_CODE-vol${VOL}-s$SHARD.db" in run
    assert "--shard ${SHARD}/${SHARDS}" in run


def test_the_smoke_build_merges_its_single_part():
    """A part is not a queryable corpus: the index is built in the merge, and the
    markdown is split into its own file, so the smoke job must merge before testing."""
    run = _step("smoke", "Build the smoke corpus")
    assert "merge_corpus" in run
    assert "--limit 500" in run
    assert "--jobs 1" in run, "--limit is per worker; one worker keeps the selection exact"


def test_pageviews_are_cached_and_the_fetch_is_skipped_on_a_hit():
    """Downloading and decompressing 3.86 GB is the whole cost of the planning stage.

    The extract is 64 MB and immutable for a finished month, so it is cached; the fetch
    step must then be conditional, or a hit would redo the work anyway.
    """
    doc = _load(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "build-corpus.yml"))
    steps = doc["jobs"]["plan"]["steps"]
    cache = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")]
    assert cache, "no cache step in the plan job"
    assert "views" in cache[0]["with"]["path"]
    key = cache[0]["with"]["key"]
    assert "PAGEVIEWS_MONTH" in key, "the key must follow the month, or a new month reuses old data"
    assert "lang" in key, "de-only and de+en extracts differ and must not share an entry"
    fetch = [s for s in steps if s.get("name") == "Fetch pageviews"]
    assert fetch and "cache-hit" in fetch[0]["if"], "the fetch must skip on a cache hit"


def test_pbzip2_gets_its_processor_count_attached():
    """`pbzip2 -p 4` fails: 1.1.13 cannot parse a detached argument (it cost a whole run)."""
    run = _step("plan", "Fetch pageviews")
    assert 'pbzip2 -dc -p"$(nproc)"' in run


def test_the_pageviews_extract_stays_in_the_cached_directory():
    """The cache archives one directory; the upload reads from it. They must agree.

    A step once moved the .tsv files up a level after writing them, so the cache saved an
    empty archive — a 0.0 MB entry that a later run would have "hit" and then found nothing.
    """
    doc = _load(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "build-corpus.yml"))
    steps = doc["jobs"]["plan"]["steps"]
    cache = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")][0]
    upload = [s for s in steps if s.get("name") == "Upload pageviews"][0]
    cached_dir = cache["with"]["path"].rstrip("/")
    uploaded = upload["with"]["path"]
    assert uploaded.startswith(cached_dir + "/"), (uploaded, cached_dir)
    run = [s for s in steps if s.get("name") == "Fetch pageviews"][0]["run"]
    assert "mv " not in run, "a step must not move the extracts out of the cached directory"


def test_every_action_runs_on_a_supported_node():
    """GitHub forces node20 actions onto node24 and warns on every run.

    The warning named `actions/download-artifact@v4` and `actions/cache@v4`; the first was
    already bumped, the second was added by hand at an old major. Pin the *runtime*, not the
    version number: `using:` in the action's own action.yml is the thing that matters.
    """
    import urllib.request

    doc = _load(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "build-corpus.yml"))
    seen = {}
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                seen[uses] = True
    for uses in seen:
        spec = uses.split("  #")[0].strip()
        if not spec.startswith("actions/"):
            continue                     # third-party ones are pinned to a SHA we trust
        repo, _, ref = spec.partition("@")
        url = "https://raw.githubusercontent.com/%s/%s/action.yml" % (repo, ref)
        try:
            text = urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "slobindex"}), timeout=20
            ).read().decode()
        except Exception:
            continue                     # offline: the other workflow tests still run
        using = next((ln.split("using:")[1].strip().strip('\'"') for ln in text.splitlines()
                      if "using:" in ln), "")
        assert "node20" not in using, "%s runs on %s; bump it" % (spec, using)


def test_the_shard_plan_fills_the_concurrency_window_once():
    """Wall clock is (waves x shard time), so the plan should use the whole window, not half.

    At a fixed 600k articles per job, de needed 9 of 20 slots and its largest shard took 115
    minutes where 67 had sufficed at 250k. The planner now sizes per language; volumes are
    indivisible, so the count is a step function and lands at or below the window.
    """
    from slobindex.build.fetch_slobs import plan_shards

    concurrency = 20
    for name, volumes in (("de", {1: 1_800_000, 2: 2_200_000, 3: 1_100_000}),
                          ("en", dict.fromkeys(range(1, 8), 1700000))):
        rows, per_job = plan_shards(volumes, concurrency=concurrency)
        assert len(rows) <= concurrency, "%s needs %d shards" % (name, len(rows))
        assert per_job >= 250_000, "a shard below 250k is all startup"
        # every volume's shards are equal, so the largest shard is the per-job size
        for vol, n in volumes.items():
            shards = sum(1 for r in rows if r["vol"] == vol)
            assert -(-n // shards) <= per_job * 1.01


def test_the_workflow_uses_the_planner():
    """The plan step must call plan_shards, not carry its own copy of the arithmetic."""
    text = (ROOT / ".github/workflows/build-corpus.yml").read_text()
    assert "plan_shards(" in text
    assert "ARTICLES_PER_JOB" not in text


def test_the_image_measurement_lives_in_a_lintable_file():
    """A ~150-line heredoc inside a workflow cannot be linted, imported or unit tested, and
    it crashed on a KeyError that any editor would have flagged. The workflow must call a
    real module instead of carrying the code."""
    workflow = (ROOT / ".github/workflows/jxl-truncation.yml").read_text()
    assert "tools/measure_images.py" in workflow
    body = workflow.split("python - <<", 1)
    assert len(body) == 1, "the workflow carries inline python again"
    tool = ROOT / "tools/measure_images.py"
    assert tool.exists()
    ast.parse(tool.read_text())     # parses, and ruff covers the rest


def test_every_job_that_runs_a_builder_installs_the_build_extra():
    """Per job, not per file: build #44's merge job had no sync step while its siblings did.

    `uv run` builds a bare venv, so a job without `--extra build` has no zstandard and dies at
    the first segment it tries to decompress — which, for the merge, is 40 minutes in. Checking
    the file as a whole passed, because other jobs in it sync.
    """
    for path in WORKFLOWS:
        doc = yaml.safe_load((ROOT / ".github/workflows" / os.path.basename(path)).read_text())
        for name, job in (doc.get("jobs") or {}).items():
            steps = job.get("steps") or []
            runs = "\n".join(str(s.get("run", "")) for s in steps)
            if "python -m slobindex.build" not in runs:
                continue
            all_runs = "\n".join(str(s.get("run", "")) for s in steps)
            # the point is that zstandard is installed, not how: most jobs use `uv sync
            # --extra build`, while the container-based image job installs it into its own venv
            assert ("--extra build" in all_runs or "--extra all" in all_runs
                    or ("pip install" in all_runs and "zstandard" in all_runs)), (
                "%s: job %r runs a builder without zstandard" % (os.path.basename(path), name))


def test_the_merge_fails_fast_when_zstandard_is_missing():
    """The import must be at module scope so a bare venv fails in seconds, not mid-merge."""
    import ast

    tree = ast.parse((ROOT / "slobindex/build/merge_corpus.py").read_text())
    top = {n.names[0].name.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom)}
    assert "segments" in top, "merge_corpus imports segments lazily again"


def test_no_unguarded_head_in_a_pipefail_step():
    """`set -euo pipefail` plus `... | head` is a SIGPIPE waiting to happen.

    The probe step ended with `ls -la jxl-visual | head -12`, which exits 141 (128+SIGPIPE) as
    soon as ls writes more than head reads — and pipefail turns that into a failed job *after*
    everything worked. jxl-progressive run #7 died exactly there, with the artifact and the
    summary already produced.
    """
    for path in WORKFLOWS:
        text = (ROOT / ".github/workflows" / os.path.basename(path)).read_text()
        assert "pipefail" in text
        for n, line in enumerate(text.splitlines(), 1):
            body = line.strip()
            if body.startswith("#") or "|" not in body or "head -" not in body:
                continue
            assert "|| true" in body or "|| echo" in body, (
                "%s:%d pipes into head under pipefail (use sed -n, which reads to EOF): %s"
                % (path, n, body))


def test_every_builder_invocation_shares_one_dictionary():
    """A per-job dictionary forces the merge to recompress the whole corpus.

    Measured at 2.2x: parts compress at 0.200 with their volume's dictionary, and merge #7
    produced 14.1 GB where ~6.3 GB was achievable. So the build trains one dictionary per
    language (from one volume) and every job of that language passes --dict; the merge then
    copies segments verbatim.
    """
    text = (ROOT / ".github/workflows/build-corpus.yml").read_text()
    assert "name: dictionary" in text, "no dict job"
    assert "--train-dict" in text
    # the dict job must run before the jobs that consume it
    assert "needs: [plan, fetch, dict]" in text
    # both places that build a part pass it
    assert text.count('--dict $DICT') >= 2, text.count("--dict $DICT")
    # and each passes it only when the artifact is there, with a warning otherwise
    assert text.count("::warning::no dictionary artifact") == 1


def test_one_dictionary_per_language_not_per_shard():
    """The dict job must not inherit the shard matrix.

    It did: `matrix: fromJSON(needs.plan.outputs.matrix)` is one entry per *shard*, so build
    #43 trained six identical dictionaries (six volume downloads). The plan now publishes
    `dicts` — one entry per language, first volume — and the job uses that.

    The smoke job also failed with "Artifact not found: dict-de" because it only needed
    `plan`: it asked for the dictionary before the job producing it had run.
    """
    text = (ROOT / ".github/workflows/build-corpus.yml").read_text()
    assert "dicts: ${{ steps.m.outputs.dicts }}" in text
    assert "matrix: ${{ fromJSON(needs.plan.outputs.dicts) }}" in text
    smoke = text[text.index("  smoke:"):]
    assert "needs: [plan, dict]" in smoke.split("runs-on:")[0]


def test_probe_options_are_passed_with_equals():
    """A value that can start with '-' must be passed as --opt=value.

    '--group-order -1' was parsed as a flag and argparse refused the run before any work
    happened. The same shape applies to every option the probe grows.
    """
    text = (ROOT / ".github/workflows/jxl-progressive.yml").read_text()
    for opt in ("variants", "efforts", "distances", "widths", "limit"):
        assert '--%s="${{ inputs.%s }}"' % (opt, opt) in text, opt
        assert "--%s -" % opt not in text


def test_the_dictionary_is_cached_but_keyed_by_dump_and_params():
    """The dictionary is a pure function of (lang, dump, training parameters).

    It costs a 4.2 GB slob download and ~5 minutes, so caching it is free money — but a key
    that ignores the dump would silently reuse last month's vocabulary. That is not a
    correctness bug (a zstd dictionary is just bytes), which is exactly why it would go
    unnoticed: the parts would simply compress worse. The key carries the dump and a version
    for the training parameters, and the volume download is skipped on a hit.
    """
    text = (ROOT / ".github/workflows/build-corpus.yml").read_text()
    assert "zstd-dict-${{ matrix.lang }}-${{ inputs.dump || '20261101' }}-v1" in text
    assert "steps.dict.outputs.cache-hit != 'true'" in text
    # the expensive step inside the dict job must be the one that is skipped
    job = text[text.index("  dict:"):text.index("  volume:")]
    dl = job.index("name: Download the volume")
    assert "if: steps.dict.outputs.cache-hit != 'true'" in job[dl:dl + 300]
