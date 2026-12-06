"""Guard the workflow files: GitHub refuses the whole file over what YAML tolerates.

A duplicate key is the trap that matters. `yaml.safe_load` accepts it (last wins), so a
workflow looked fine locally while GitHub created **zero jobs** and reported the run as
failed with the file path as its name. That is silent breakage of every check in the
repo, so it gets a test.
"""

from __future__ import annotations

import glob
import os

import pytest
import yaml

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
