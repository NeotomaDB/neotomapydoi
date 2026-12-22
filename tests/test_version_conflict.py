from unittest.mock import MagicMock

import pytest

from neotomadoi import neotomaDOI


@pytest.mark.parametrize("published,history,sent_before", [
    ("1.2", None, False),   # never updated from here
    ("2.0", "2.0", False),  # agrees with history
    ("2.0", None, True),    # a data update whose reply was lost
    ("3.0", "2.0", True),
])
def test_version_conflict(published, history, sent_before):
    con = MagicMock()
    con.cursor.return_value.__enter__.return_value.fetchone.return_value = history and (history,)
    obj = neotomaDOI(datasetid=1)
    obj.identifiers = {"identifier": "10.21233/a"}
    obj.meta = {"version": published}
    assert bool(obj.version_conflict(con)) is sent_before
