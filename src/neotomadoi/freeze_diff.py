"""Decide whether a dataset has changed since its DOI was last described.

Two comparisons, both pure functions:

* `snapshot_changes()`: a stored `doi.frozen` record against what
  `doi.doifreeze()` returns now. Samples and chronologies are "data"; site,
  dataset and people are "metadata".
* `metadata_changes()`: the DataCite record against the metadata Neotoma
  would send now. `neotomaDOI.meta_diff()` wraps it.

`next_version()` is the version rule `neotomaDOI.update_doi()` applies.
"""

import json

from deepdiff import DeepDiff

# `doi` appears in a snapshot only once a DOI exists, so it always differs from
# the freeze taken just before minting.
_IGNORED = {"doi"}
# Row ids that change when a record is re-entered with the same content.
_ROW_IDS = {"chroncontrolid", "analysisunitid"}
# Fields `doifreeze()` has gained over time. Their absence from a whole stored
# snapshot says nothing about the data, so they are compared only when the stored
# snapshot has them. The cost: a dataset's first ever note of one kind is missed.
_LATE_FIELDS = {"analysisunitnotes", "samplenotes", "analysisdate", "collectors",
                "geopolitical", "taxonid", "taxongroup", "ecologicalgroup"}
_PEOPLE = {"sampleanalyst", "contact"}

# The keys Neotoma sends for each DataCite property. DataCite adds others of its
# own (`affiliation`, `nameType`, ...), which must not read as a change.
# `rightsList` is left out: it is fixed configuration, and DataCite rewrites it
# to the SPDX wording, so it would differ on every DOI.
_SENT_KEYS = {
    "creators": {"name", "nameIdentifiers", "nameIdentifier", "nameIdentifierScheme", "schemeUri"},
    "contributors": {"name", "contributorType", "nameIdentifiers", "nameIdentifier",
                     "nameIdentifierScheme", "schemeUri"},
    "titles": {"title", "lang"},
    "subjects": {"subject", "subjectScheme", "schemeUri", "valueUri", "classificationCode"},
    "geoLocations": {"geoLocationPlace", "geoLocationBox", "westBoundLongitude",
                     "eastBoundLongitude", "southBoundLatitude", "northBoundLatitude"},
    "relatedIdentifiers": {"relatedIdentifier", "relationType", "relatedIdentifierType"},
    "dates": {"date", "dateType"},
    "descriptions": {"description", "descriptionType", "lang"},
    "types": {"resourceType", "resourceTypeGeneral"},
    "formats": None,
    "language": None,
    "publisher": None,
}
_CASELESS = {"lang", "language", "relatedIdentifier"}
OPENALEX = "OpenAlex Topic"


def _canonical(value, drop=frozenset(), key=None):
    """Normalise ordering, empties and number formatting so only content differs."""
    if isinstance(value, str) and value.startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, dict):
        out = {k: _canonical(v, drop, k) for k, v in value.items() if k not in drop}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        items = [_canonical(v, drop, key) for v in value]
        items = [v for v in items if v not in (None, "", [], {})]
        # Some older freezes repeat entries, so identical ones count once.
        unique = {json.dumps(v, sort_keys=True): v for v in items}
        return [unique[k] for k in sorted(unique)]
    if isinstance(value, float):
        value = round(value, 6)
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        value = value.strip()
        return value.lower() if key in _CASELESS else value
    return value


def _paths(value, prefix=()):
    """Every key path in a structure, tagged by kind, with list positions collapsed."""
    found = set()
    if isinstance(value, dict):
        for k, v in value.items():
            found.add((prefix + (k,), isinstance(v, dict)))
            found |= _paths(v, prefix + (k,))
    elif isinstance(value, list):
        for v in value:
            found |= _paths(v, prefix)
    return found


def _prune(value, keep, prefix=()):
    if isinstance(value, dict):
        return {k: _prune(v, keep, prefix + (k,)) for k, v in value.items()
                if (prefix + (k,), isinstance(v, dict)) in keep}
    if isinstance(value, list):
        return [_prune(v, keep, prefix) for v in value]
    return value


def _is_legacy(record):
    """Older snapshots nest the site under `data.dataset`; current ones under `data.site`."""
    return "dataset" in record.get("data", {})


def _layout(record):
    """One shape for both snapshot layouts."""
    data = record.get("data", {})
    if _is_legacy(record):
        site = dict(data["dataset"].get("site") or {})
        dataset = data["dataset"].get("dataset")
    else:
        site = dict(data.get("site") or {})
        dataset = site.pop("dataset", None)
    return {
        "site": site,
        "dataset": dataset,
        "samples": data.get("samples"),
        "chronologies": record.get("chronologies"),
    }


def _people(value):
    """Every analyst and chronology contact entry, wherever it is nested."""
    if isinstance(value, list):
        return [p for v in value for p in _people(v)]
    if not isinstance(value, dict):
        return []
    found = []
    for k, v in value.items():
        found += [v] if k in _PEOPLE else _people(v)
    return found


def _keys(value):
    return {path[-1] for path, _ in _paths(value)}


def _without(value, keys):
    if isinstance(value, dict):
        return {k: _without(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_without(v, keys) for v in value]
    return value


def _data_part(snapshot):
    return _canonical({k: snapshot.get(k) for k in ("samples", "chronologies")},
                      drop=_IGNORED | _ROW_IDS | _PEOPLE)


def _metadata_part(snapshot):
    people = _people([snapshot.get("samples"), snapshot.get("chronologies")])
    unique = {json.dumps(_canonical(p), sort_keys=True) for p in people}
    return _canonical({"site": snapshot.get("site"), "dataset": snapshot.get("dataset"),
                       "people": sorted(unique)}, drop=_IGNORED)


def _describe(old, new, limit=5):
    diff = DeepDiff(old, new)
    return [f"{kind} ({len(paths)}): {', '.join(str(p) for p in list(paths)[:limit])}"
            for kind, paths in diff.items()]


def snapshot_changes(stored: dict, current: dict) -> dict:
    """_Compare a stored freeze with a freshly generated one._

    When the two use different layouts, only fields present in both are compared,
    so fields that `doifreeze()` has gained since are not reported as changes.

    Returns:
        dict: `data` and `metadata`, each a list of difference summaries that is
        empty when nothing changed.
    """
    old, new = _layout(stored), _layout(current)
    if _is_legacy(stored) != _is_legacy(current):
        keep = _paths(old) & _paths(new)
        old, new = _prune(old, keep), _prune(new, keep)
    new = _without(new, _LATE_FIELDS - _keys(old))
    return {
        "data": _describe(_data_part(old), _data_part(new)),
        "metadata": _describe(_metadata_part(old), _metadata_part(new)),
    }


def _only(value, keys):
    if isinstance(value, dict):
        return {k: _only(v, keys) for k, v in value.items() if keys is None or k in keys}
    if isinstance(value, list):
        return [_only(v, keys) for v in value]
    return value


def _comparable(field, value):
    if field == "publisher" and isinstance(value, dict):
        value = value.get("name")
    if field == "subjects":
        value = [s for s in value or [] if s.get("subjectScheme") != OPENALEX]
    if field == "dates":
        # An "Updated" date alone is a resubmission, not a change in content.
        value = [d for d in value or [] if d.get("dateType") != "Updated"]
    if field == "geoLocations":
        value = [
            {**g, "geoLocationBox": {k: float(v) for k, v in g.get("geoLocationBox", {}).items()}}
            for g in value or []
        ]
    return _canonical(_only(value, _SENT_KEYS[field]), key=field)


def metadata_changes(published: dict, current: dict) -> list:
    """_Compare DataCite's record with the metadata Neotoma would send now._

    `version`, `sizes`, `publicationYear`, OpenAlex subjects and "Updated" dates
    are deliberately ignored.

    Returns:
        list: names of the properties that differ.
    """
    return [
        field for field in _SENT_KEYS
        if current.get(field) is not None
        and _comparable(field, published.get(field)) != _comparable(field, current.get(field))
    ]


def next_version(old: str, data_changed: bool) -> str:
    """_Major bump for a data change, minor bump for a metadata-only change._

    >>> next_version("1.0", True), next_version("1.3", False), next_version(None, True)
    ('2.0', '1.4', '2.0')
    """
    major, _, minor = (old or "1.0").partition(".")
    if data_changed:
        return f"{int(major) + 1}.0"
    return f"{major}.{int(minor or 0) + 1}"
