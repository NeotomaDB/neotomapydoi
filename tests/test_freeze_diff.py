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


def test_new_row_ids_alone_are_not_changes():
    stored = current({**SAMPLE, "ages": [{"age": 100, "chronologyid": 1}]})
    now = current({**SAMPLE, "sampleid": 2, "ages": [{"age": 100, "chronologyid": 9}]})
    assert changed(stored, now) == set()


def test_author_order_is_content():
    ab = {"creators": [{"name": "A"}, {"name": "B"}]}
    assert metadata_changes(ab, {"creators": ab["creators"][::-1]}) == ["creators"]


def test_small_measurements_stay_distinct():
    def with_value(v):
        return current({**SAMPLE, "datum": [{"variablename": "Picea", "value": v}]})
    assert changed(with_value(1e-7), with_value(2e-7)) == {"data"}
    assert changed(with_value(0.3), with_value(0.1 + 0.2)) == set()


def test_analysts_swapped_between_samples_are_a_change():
    def pair(first, second):
        now = current({**SAMPLE, "depth": 1, "sampleanalyst": [{"contactname": first}]})
        now["data"]["samples"].append(
            {**SAMPLE, "depth": 2, "sampleanalyst": [{"contactname": second}]})
        return now
    assert changed(pair("A", "B"), pair("B", "A")) == {"metadata"}


def test_removals_are_seen_across_layouts():
    nothing = current()
    nothing["data"]["samples"] = []
    assert "data" in changed(legacy(), nothing)
    assert "data" in changed(legacy(), current({**SAMPLE, "datum": []}))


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
