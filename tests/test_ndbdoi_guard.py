from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import ndbdoi


class FakeCon:
    """Stands in for a psycopg2 connection; `existing` maps datasetid -> DOIs."""

    def __init__(self, existing):
        self.existing = existing

    def cursor(self):
        con = self
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.execute.side_effect = lambda sql, params: setattr(cur, "rows", con.existing.get(params[0], []))
        cur.fetchall.side_effect = lambda: [(d,) for d in cur.rows]
        return cur


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """Run ndbdoi.main for the given dataset ids; returns (exit code, output, neotomaDOI mock)."""
    monkeypatch.setenv("DCITE", "{}")
    monkeypatch.chdir(tmp_path)  # keep any log files out of the repo

    def _run(datasets, existing, update=False):
        doi_cls = MagicMock()
        doi_cls.return_value.identifiers = None
        doi_cls.return_value.mint_doi.return_value = {
            "action": "published", "doi": "10.0/new", "message": "minted", "version": "1.0"}
        doi_cls.return_value.data = {}
        monkeypatch.setattr(ndbdoi.neotomadoi, "credentials", MagicMock())
        monkeypatch.setattr(ndbdoi.neotomadoi, "neo_connect", lambda tank=False: FakeCon(existing))
        monkeypatch.setattr(ndbdoi.neotomadoi, "neotomaDOI", doi_cls)
        args = SimpleNamespace(tank=True, mint=False, output="minting", update=update,
                               force=False, weeks=2, datasets=[datasets])
        code = ndbdoi.main(args)
        return code, capsys.readouterr().out, doi_cls
    return _run


def test_dataset_with_doi_is_skipped(run):
    code, out, doi_cls = run([74488], {74488: ["10.21233/y8fq-k147"]})
    assert code == 0
    assert "Skipped (already has DOI: 10.21233/y8fq-k147)" in out
    assert "0 ok, 1 skipped, 0 failed" in out
    doi_cls.assert_not_called()


def test_all_existing_dois_are_reported(run):
    _, out, _ = run([74488], {74488: ["10.21233/a", "10.21233/b"]})
    assert "10.21233/a, 10.21233/b" in out


def test_dataset_without_doi_proceeds(run):
    code, out, doi_cls = run([74487], {})
    assert code == 0
    doi_cls.return_value.mint_doi.assert_called_once()
    assert "1 ok, 0 skipped, 0 failed" in out


def test_only_datasets_with_doi_are_skipped(run):
    _, _, doi_cls = run([74487, 74488], {74488: ["10.21233/y8fq-k147"]})
    assert doi_cls.call_count == 1
    assert doi_cls.call_args.kwargs["datasetid"] == 74487


def test_update_flag_bypasses_guard(run):
    _, _, doi_cls = run([74488], {74488: ["10.21233/y8fq-k147"]}, update=True)
    doi_cls.return_value.mint_doi.assert_called_once()
