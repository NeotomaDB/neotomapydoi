from copy import deepcopy

from neotomadoi.freeze_diff import metadata_changes, next_version, snapshot_changes

SAMPLE = {
    "sampleid": 1,
    "depth": 5,
    "datum": [{"variablename": "Picea", "value": 3, "units": "NISP"}],
    "sampleanalyst": [{"contactname": "A"}],
}
SITE = {"sitename": "Lake", "altitude": 100}
DATASET = {"database": "EPD", "datasetpi": [{"contactname": "A"}]}


def current(sample=SAMPLE, site=SITE, dataset=DATASET):
    return {"data": {"site": {**site, "dataset": dataset}, "samples": [deepcopy(sample)]},
            "chronologies": {"chronologies": []}}


def legacy():
    return {"data": {"dataset": {"site": {**SITE, "handle": "L1"}, "dataset": DATASET},
                     "samples": [deepcopy(SAMPLE)]},
            "chronologies": {"chronologies": []}}


def changed(stored, now):
    return {k for k, v in snapshot_changes(stored, now).items() if v}


def test_old_layout_and_added_fields_are_not_changes():
    sample = deepcopy(SAMPLE)
    sample["datum"][0]["taxonid"] = 42
    sample["samplenotes"] = "new field"
    assert changed(legacy(), current(sample, dataset={**DATASET, "doi": ["10.1/x"]})) == set()


def test_repeated_entries_and_number_format_are_not_changes():
    stored = current()
    stored["data"]["samples"].append(deepcopy(SAMPLE))
    assert changed(stored, current({**SAMPLE, "depth": 5.0})) == set()


def test_changed_value_is_a_data_change():
    sample = deepcopy(SAMPLE)
    sample["datum"][0]["value"] = 4
    assert changed(current(), current(sample)) == {"data"}
    assert changed(legacy(), current(sample)) == {"data"}


def test_changed_people_and_site_are_metadata_changes():
    assert changed(current(), current({**SAMPLE, "sampleanalyst": [{"contactname": "B"}]})) == {"metadata"}
    assert changed(current(), current(site={**SITE, "altitude": 101})) == {"metadata"}


def test_datacite_additions_are_not_changes():
    sent = {"creators": [{"name": "A"}], "publisher": "Neotoma", "dates": [],
            "subjects": [{"subject": "Paleoecology"}]}
    published = {
        "creators": [{"name": "A", "affiliation": [], "nameType": "Personal"}],
        "publisher": {"name": "Neotoma"},
        "dates": [{"date": "2026-01-01", "dateType": "Updated"}],
        "subjects": [{"subject": "Paleoecology"},
                     {"subject": "Pollen", "subjectScheme": "OpenAlex Topic"}],
        "sizes": ["1 kB"],
    }
    assert metadata_changes(published, sent) == []


def test_changed_author_is_reported():
    assert metadata_changes({"creators": [{"name": "A"}]},
                            {"creators": [{"name": "B"}]}) == ["creators"]


def test_next_version():
    assert next_version("1.0", data_changed=True) == "2.0"
    assert next_version("2.3", data_changed=False) == "2.4"
    assert next_version(None, data_changed=False) == "1.1"
