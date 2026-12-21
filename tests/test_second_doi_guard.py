from unittest.mock import MagicMock

import requests

from neotomadoi import dataciteTestMode, neo_identifier, neotomaDOI


def fake_con(dois):
    con = MagicMock()
    con.cursor.return_value.__enter__.return_value.fetchall.return_value = [{"doi": d} for d in dois]
    return con


def fake_client(handle):
    client = MagicMock()
    client.mode.return_value = {"handle": handle}
    return client


def test_identifier_only_matches_the_current_prefix():
    obj = neotomaDOI(datasetid=1)
    obj.client = fake_client("10.21381")
    assert neo_identifier(fake_con(["10.21233/a"]), obj) == {}
    assert (obj.doi_rows, obj.doi_count) == (1, 0)


def test_production_never_posts_for_a_dataset_with_any_doi(monkeypatch):
    post = MagicMock()
    monkeypatch.setattr(requests, "post", post)
    obj = neotomaDOI(datasetid=1)
    obj.client = fake_client("10.21233")
    obj.dataciteMode = dataciteTestMode.prod
    obj.data = {"creators": [], "dates": [{"dateType": "Submitted", "date": "2020-01-01"}]}
    obj._set_update()
    obj.identifiers, obj.doi_rows = {}, 1

    assert obj.mint_doi()["action"] == "skipped"
    post.assert_not_called()
