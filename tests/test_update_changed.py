import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import update_changed  # noqa: E402


def database(monkeypatch, name):
    con = MagicMock()
    con.cursor.return_value.__enter__.return_value.fetchone.return_value = (name,)
    monkeypatch.setattr(update_changed.neotomadoi, "neo_connect", lambda tank: con)
    return con


@pytest.mark.parametrize("production,name", [(True, "neotomatank"), (False, "neotoma")])
def test_wrong_database_is_refused(monkeypatch, production, name):
    database(monkeypatch, name)
    with pytest.raises(SystemExit):
        update_changed.connect(production)


def test_connection_is_read_only(monkeypatch):
    con = database(monkeypatch, "neotoma")
    update_changed.connect(True)
    con.set_session.assert_called_once_with(readonly=True)


def test_production_send_needs_a_list():
    with pytest.raises(SystemExit):
        update_changed.parse_args(["--production", "--execute"])


def test_empty_dataset_list_is_refused():
    with pytest.raises(SystemExit):
        update_changed.parse_args(["--datasets", "", "--execute"])


@pytest.mark.parametrize("extra", [["--datasets", "1"], ["--signal", "modified"], ["--quiet-days", "0"]])
def test_auto_is_only_the_waited_search(extra):
    with pytest.raises(SystemExit):
        update_changed.parse_args(["--production", "--execute", "--auto", *extra])


def test_auto_may_send_without_a_list():
    args = update_changed.parse_args(["--production", "--execute", "--auto"])
    assert args.quiet_days == 7


def test_search_waits_on_the_latest_submission():
    con = MagicMock()
    cur = con.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [(2,), (1,)]
    assert update_changed.candidates(con, "resubmitted", 7) == [1, 2]
    query, values = cur.execute.call_args.args
    assert "MAX(s.submissiondate)::date <= CURRENT_DATE - %(quiet_days)s" in query
    assert values == {"quiet_days": 7}


def test_only_one_sender_at_a_time():
    con = MagicMock()
    con.cursor.return_value.__enter__.return_value.fetchone.return_value = (False,)
    with pytest.raises(SystemExit):
        update_changed.lock_sending(con)


def test_datasets_file(tmp_path):
    listed = tmp_path / "bump.txt"
    listed.write_text("16\n1001, 4553\n")
    args = update_changed.parse_args(["--production", "--execute", "--datasets-file", str(listed)])
    assert args.datasets == [16, 1001, 4553]
    listed.write_text("")
    with pytest.raises(SystemExit):
        update_changed.parse_args(["--datasets-file", str(listed)])
