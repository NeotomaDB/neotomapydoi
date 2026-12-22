from datetime import datetime, timedelta
from json import dumps, load
from warnings import warn

import jsonschema
import psycopg2
import psycopg2.extras
import requests
import yaml
from datacite import schema45
from psycopg2.extras import Json

from .activity import activity
from .credentials import credentials
from .databaseMode import databaseMode
from .dataciteTestMode import dataciteTestMode
from .exceptions import DatasetNotReady
from .freeze_diff import OPENALEX, metadata_changes, next_version, snapshot_changes
from .fetch_metadata import (
    neo_contributors,
    neo_creators,
    neo_dates,
    neo_description,
    neo_identifier,
    neo_location,
    neo_relatedIdentifiers,
    neo_size,
    neo_subjects,
    neo_title,
)
from .neo_connect import neo_connect


class neotomaDOI:
    """Manages DOI metadata generation and registration with DataCite for Neotoma datasets.

    This class handles the complete workflow of creating, validating, and publishing
    Digital Object Identifiers (DOIs) for paleological datasets in the Neotoma database.
    The `neotomaDOI()` class interfaces with both the Neotoma database (to extract metadata)
    and the DataCite API (to register DOIs).

    Typical Workflow:
        1. Create instance with a dataset ID
        2. Set credentials with set_user()
        3. Call update() to populate metadata from database
        4. Validate the metadata with validate()
        5. Freeze the dataset with freeze_data()
        6. Mint or update the DOI with mint_doi()

    Attributes:
        datasetid (int): The Neotoma dataset identifier
        data (dict): The DataCite metadata object (follows DataCite schema)
        identifiers (dict): The DOI identifier info (if one exists)
        meta (dict): Current DOI metadata from DataCite (if DOI exists)
        activity (list): History of DOI events from DataCite
        dataciteMode (dataciteTestMode): API mode (test or prod)
        databaseMode (databaseMode): Database mode (tank or prod)
        strict (bool): If True, raises errors for data state issues; if False, warns only

    Examples:
        >>> doi = neotomaDOI(datasetid=12345, defaults="neotomadoi.yaml")
        >>> doi.set_user(credentials_obj)
        >>> doi.update()  # Fetch metadata from database
        >>> doi.mint_doi()  # Publish to DataCite
    """

    _INSERT_DOI_DATASET_ = """INSERT INTO ndb.datasetdoi (datasetid, doi, published, recdatecreated)
                                VALUES (%(datasetid)s, %(identifier)s, %(publish)s, NOW()::timestamp)
                                ON CONFLICT (datasetid, doi)
                                DO UPDATE
                                SET recdatemodified=NOW()::timestamp
                                RETURNING datasetid"""

    _INSERT_DOI_METADATA_ = """INSERT INTO doi.doimeta(doi, meta, datasetid)
                               VALUES (%(doi)s, %(meta)s, %(datasetid)s)
                               ON CONFLICT (doi, datasetid) DO NOTHING;"""

    _INSERT_DOI_HISTORY_ = """INSERT INTO doi.doihistory
                                (doi, datasetid, datacite_mode, version, change_type, meta, frozen_at)
                              VALUES (%(doi)s, %(datasetid)s, %(mode)s, %(version)s,
                                      %(change_type)s, %(meta)s, %(frozen_at)s);"""

    def __init__(self, datasetid: int, defaults: str = None):
        if defaults:
            with open(defaults) as file:
                self.defaults = yaml.safe_load(file)
        else:
            self.defaults = {}
        self.datasetid = datasetid
        self.dataciteMode = dataciteTestMode.test
        self.databaseMode = databaseMode.tank
        self.data = {
            "creators": None,
            "titles": None,
            "publisher": self.defaults.get("publisher"),
            "publicationYear": str(datetime.now().year),
            "types": self.defaults.get("types"),
            "schemaVersion": self.defaults.get("schemaVersion"),
            "language": self.defaults.get("language"),
            "rightsList": self.defaults.get("rightsList"),
            "formats": self.defaults.get("formats"),
        }
        self.meta = {}
        self.doi_count = 0
        self.doi_rows = 0
        self.schema = None
        self.client = None
        self.datacite_url = dataciteTestMode.test
        self.strict = True
        self._updated = False
        self._validated = False
        self._data_hash = None

    def __str__(self):
        return dumps(self.data)

    def add_schema(self, schema: str):
        """_Add additional DataCite schema metadata to the NeotomaDOI object._

        Args:
            schema (str): _A valid file path to a valid DataCite JSON schema._
        """
        with open(schema, encoding="UTF-8") as f:
            self.schema = load(f)

    def validate(self, schema: str = None) -> bool:
        """Validate the current DOI metadata prior to minting the DOI.
        This function tests the metadata as stored in the `data` attribute of the neotomaDOI object against the existing
        DataCite dataset schema. The function uses the `schema45.validator` function in the `datacite` Python package.

        Validation is required for any dataset before it can be minted. The `validate` function sets the `_validated` flag
        which also triggers the `_data_hash` call.

        Args:
            schema (str, optional): _A valid DataCite JSON schema_. Defaults to None.

        Raises:
            jsonschema.exceptions.ValidationError: _Validation errors from the `jsonschema` package._

        Returns:
            _bool_: _Returns True if the function passes the schema, else raises an error._
        """
        if schema is not None:
            self.add_schema(schema)

        try:
            if self.schema is not None:
                validation = jsonschema.validate(instance=self.data, schema=self.schema)
                self._validated = True
                self._set_update()

            else:
                validation = schema45.validator.validate(self.data)
                self._validated = True
                self._set_update()
        except jsonschema.exceptions.ValidationError as e:
            raise jsonschema.exceptions.ValidationError(
                f"Dataset {self.datasetid} validation failed. "
                f"Field: {'.'.join(str(p) for p in e.path) if e.path else 'root'}. "
                f"Error: {e.message}"
            ) from e
        return validation

    def _set_update(self) -> bool:
        """Record an update to the DOI record.


        This changes state for the `_updated` flag, and records a new hash in `_data_hash`.

        Returns:
            bool: _Confirms the method has run._
        """

        self._updated = True
        self._data_hash = hash(str(self.data))
        return True

    def update(self):
        """_Add relevant metadata for DOI minting from the remote database._

        Raises:
            ValueError: _If critical metadata is missing, or is formatted incorrectly, then raise an error._
        """

        assert self.datasetid is not None, (
            "The datasetid must be defined before calling .update()"
        )

        con = neo_connect(tank=(self.databaseMode.name == "tank"))

        # Track what we're doing for better error messages
        metadata_steps = [
            ("creators", lambda: neo_creators(con, self)),
            ("contributors", lambda: neo_contributors(con, self)),
            ("titles", lambda: [neo_title(con, self)]),
            ("subjects", lambda: neo_subjects(con, self)),
            ("geoLocations", lambda: neo_location(con, self)),
            ("identifiers", lambda: neo_identifier(con, self)),
            ("relatedIdentifiers", lambda: neo_relatedIdentifiers(con, self)),
            ("dates", lambda: neo_dates(con, self)),
            ("sizes", lambda: neo_size(con, self)),
            ("descriptions", lambda: neo_description(con, self)),
        ]

        for field_name, fetch_func in metadata_steps:
            try:
                if field_name == "identifiers":
                    self.identifiers = fetch_func()
                else:
                    self.data[field_name] = fetch_func()
            except Exception as e:
                warn(
                    f"Dataset {self.datasetid}: Failed to fetch optional '{field_name}' metadata. "
                    f"Error: {type(e).__name__}: {str(e)}. "
                    f"This field will be None.",
                    UserWarning,
                )
                if field_name == "identifiers":
                    self.identifiers = None
                else:
                    self.data[field_name] = None

        self.activity = None

        if self.identifiers:
            try:
                self.get_activity()
            except Exception as e:
                # History only; a DOI from the other DataCite system has none here.
                warn(f"Dataset {self.datasetid}: no DOI activity: {e}", UserWarning)

            try:
                self.get_meta()
            except Exception:
                pass

            # Identify the data as having been remotely updated, and add the hash.
            # This way we can quickly check if things have changed without needing to rely on a separate `update()` check.
        self._set_update()

    def _data_changed_since_update(self) -> bool:
        """Check if self.data has been modified since update() was called.

        The function uses the hashing method to return a signed `int` representing a numerical hash of the dict object.
        If the two hashes (past and current) are different, then we return False, otherwise, if there is no change
        then we return True.

        Returns:
            _bool_: _A boolean, letting us know whether the data has been changed._
        """
        if not self._updated:
            return None
        current_hash = hash(str(self.data))
        return current_hash != self._data_hash

    def _check_data_state(self, operation: str):
        """Check that the internal data is in valid state for minting/updating.

        We have a `strict` mode for this process, where, if a dataset has been changed since
        the dataset metadata got an `update()`, it cannot be minted or have its DOI updated. This prevents
        programmatic changes to the object metadata (self.data) from propagating through the data network.


        Args:
            operation: Name of operation being performed (for error messages)

        Raises:
            AssertionError: In strict mode, if data state is invalid

        Warns:
            UserWarning: In non-strict mode, if data state is questionable
        """
        if not self._updated:
            msg = f"{operation} called without calling update(). Ensure self.data is properly populated."
            if self.strict:
                raise AssertionError(msg)
            else:
                warn(msg, UserWarning)

        data_changed = self._data_changed_since_update()
        if data_changed:
            msg = f"{operation} called after manual data modification. Data may not match database state."
            if self.strict:
                raise AssertionError(msg)
            else:
                warn(msg, UserWarning)

    def _submission_dates(self) -> list:
        """_The dataset's submission dates, parsed, earliest first._

        Returns:
            list: _`datetime` objects for every `Submitted` entry in the dataset's
            dates, earliest first. Never empty — callers can rely on `[0]` being
            the earliest submission._

        Raises:
            DatasetNotReady: _If the dataset has no submission date at all, which
            means its owner has not submitted it yet rather than that anything is
            wrong._
        """
        submitted = [
            datetime.strptime(i.get("date"), "%Y-%m-%d")
            for i in self.data.get("dates")
            if i.get("dateType") == "Submitted"
        ]
        if not submitted:
            raise DatasetNotReady(
                f"dataset {self.datasetid} has no submission date; not submitted yet"
            )
        return sorted(submitted)

    def set_user(
        self, cred: credentials, mode: dataciteTestMode = dataciteTestMode.test
    ):
        """_Set the user credentials for the DataCite API, depending on the mode._

        Args:
            cred (credentials): _A neotomapydoi.credentials() object._
            mode (dataciteTestMode, optional): _The API mode, either test or produxtion_. Defaults to dataciteTestMode.test.

        Raises:
            TypeError: _Raised if credentials are not passed in the proper format._
        """
        if not isinstance(cred, credentials):
            raise TypeError("Credentials must be of type neotomadoi.credential")
        self.client = cred
        self.dataciteMode = mode

    def dataciteTest_mode(self):
        """_Set the DataCite API interactions to sadbox mode._

        Raises:
            ValueError: _Ensure that credentials have been passed to the datacite object._
        """
        if self.client is None:
            raise ValueError(
                "You cannot change the mode without credentials [use neotomapydoi.credentials()]."
            )
        self.dataciteMode = dataciteTestMode.test

    def dataciteProd_mode(self):
        """_Set the DataCite API mode to production._

        Raises:
            ValueError: _Raises a ValueError is the value of the self.client is not set using `object.set_user()`._
        """
        if self.client is None:
            raise ValueError("You cannot use production mode without credentials.")
        self.dataciteMode = dataciteTestMode.prod

    def databaseTank_mode(self):
        """_Set the DataCite API interactions to sadbox mode._

        Raises:
            ValueError: _Ensure that credentials have been passed to the datacite object._
        """
        if self.client is None:
            raise ValueError(
                "You cannot change the mode without credentials [use neotomapydoi.credentials()]."
            )
        self.databaseMode = databaseMode.tank

    def databaseProd_mode(self):
        """_Set the DataCite API mode to production._

        Raises:
            ValueError: _Raises a ValueError is the value of the self.client is not set using `object.set_user()`._
        """
        if self.client is None:
            raise ValueError("You cannot use production mode without credentials.")
        self.databaseMode = databaseMode.prod

    def get_mode(self):
        """_Get the current DataCite DOI access mode (test or production)._

        Returns:
            _str_: _Prints the current mode name and URL path._
        """
        return print(f"mode: {self.dataciteMode.name}; URL: {self.dataciteMode.value}")

    def get_meta(self):
        """_Obtain the current DOI metadata for the record (if it exists).

        Raises:
            ValueError: _Raises a value error when there is no DOI identifier associated with the data object._
            requests.exceptions.HTTPError: _Passes along any API errors returned from DataCite associated with the identifier provided._
        """

        if self.identifiers:
            dois = self.identifiers.get("identifier")
            auth = None
            if self.client is not None:
                account = self.client.mode(self.dataciteMode)
                auth = (account.get("username"), account.get("pw"))
            doi_call = requests.get(
                self.dataciteMode.value + dois,
                auth=auth,
                headers={
                    "Content-Type": "application/vnd.api+json",
                    "User-Agent": "Neotoma Paleoecology Database DOI System/0.1.0 (Linux; Python v3.11) email:goring@wisc.edu",
                },
                timeout=60,
            )
            if doi_call.status_code == 200:
                self.meta = doi_call.json().get("data").get("attributes")
                return self.meta
            else:
                if self.dataciteMode.name == "prod":
                    print("Production mode is set, this DOI is not resolving.")
                    raise requests.exceptions.HTTPError(doi_call.json().get("errors"))
                else:
                    # Here, if the error is 404, then it's not found. More than likely we need to
                    # actually check the production datacite location.
                    raise requests.exceptions.HTTPError(doi_call.json().get("errors"))
                    # _ = 10
        else:
            raise ValueError("There is no DOI currently associated with this object.")

    def changes(self, con) -> dict:
        """_What differs between this dataset now and what its DOI describes._

        Needs `update()` and `get_meta()` to have run. The stored side is the
        snapshot recorded for the last version sent, or the newest freeze.

        Returns:
            dict: `data` and `metadata` lists (empty when unchanged), `snapshot`
            (whether a new freeze is needed) and `frozen_at`.
        """
        # The freeze behind the version last sent. A newer freeze that was never
        # sent must not hide a change. Without history, the newest one.
        query = """
            SELECT f.download, f.recdatecreated, df.record::jsonb AS current
            FROM doi.frozen AS f
            LEFT JOIN doi.doifreeze(ARRAY[%(datasetid)s]) AS df ON df.datasetid = f.datasetid
            WHERE f.datasetid = %(datasetid)s
            ORDER BY (f.recdatecreated = (
                SELECT h.frozen_at FROM doi.doihistory AS h
                WHERE h.doi = %(doi)s AND h.datacite_mode = %(mode)s
                ORDER BY h.sent_at DESC LIMIT 1)) DESC NULLS LAST,
                f.recdatecreated DESC
            LIMIT 1;
        """
        with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(query, {"datasetid": self.datasetid,
                                "doi": self.identifiers.get("identifier"),
                                "mode": self.dataciteMode.name})
            row = cur.fetchone()
        if row is None:
            raise ValueError(f"Dataset {self.datasetid} has a DOI but no freeze to compare.")
        if row["current"] is None:
            raise ValueError(f"doi.doifreeze() returns nothing for dataset {self.datasetid}.")
        found = snapshot_changes(row["download"], row["current"])
        fields = self.meta_diff()
        return {
            "data": found["data"],
            "metadata": found["metadata"] + fields,
            "snapshot": bool(found["data"] or found["metadata"]),
            "frozen_at": row["recdatecreated"],
        }

    def version_conflict(self, con) -> str:
        """_Why DataCite's version disagrees with what was recorded here, if it does._

        An update DataCite accepted but never confirmed leaves no history row,
        and sending it again would add a second version. Needs `get_meta()`.

        Returns:
            str: The reason, or None when the two agree.
        """
        query = """
            SELECT version FROM doi.doihistory
            WHERE doi = %(doi)s AND datacite_mode = %(mode)s
            ORDER BY sent_at DESC LIMIT 1;
        """
        doi = self.identifiers.get("identifier")
        with con.cursor() as cur:
            cur.execute(query, {"doi": doi, "mode": self.dataciteMode.name})
            row = cur.fetchone()
        published = self.meta.get("version") or "1.0"
        if row and row[0] != published:
            return f"DataCite has v{published} but history has v{row[0]}; check {doi}"
        if not row and int(published.partition(".")[0]) >= 2:
            return f"DataCite has v{published} with no history; check {doi}"
        return None

    def update_doi(self) -> dict:
        """Send a new version of an existing DOI, only if the dataset changed.

        The new freeze and the `doi.doihistory` row are committed only after
        DataCite accepts the update, so a failed send is detected again next time.
        Earlier freezes are never removed.

        Returns:
            dict: {
                "action": "updated", "unchanged" or "skipped",
                "doi": str,
                "old_version": str,
                "new_version": str,
                "message": str
            }

        Raises:
            requests.RequestException: _DataCite rejected the update._
        """
        assert self.client is not None, (
            "Requires a valid DataCite client. Must call `set_user()` before updating."
        )
        assert self.identifiers, (
            "Cannot update - no existing DOI found. Use mint_doi() instead"
        )
        assert self.data.get("creators") is not None, (
            "Requires valid metadata. Call update() to populate DataCite metadata before minting."
        )
        self._check_data_state("update_doi()")

        doi = self.identifiers.get("identifier")
        if self.doi_count > 1:
            return self._not_sent(
                "skipped", f"dataset has {self.doi_count} DOIs; needs curation"
            )

        # A field that failed to load would otherwise be sent as a removal.
        missing = [k for k in ("contributors", "titles", "subjects", "geoLocations",
                               "relatedIdentifiers", "dates", "descriptions")
                   if self.data.get(k) is None]
        if missing:
            raise ValueError(f"Could not load {', '.join(missing)}; not updating {doi}.")

        self.get_meta()
        con = neo_connect(tank=(self.databaseMode.name == "tank"))
        try:
            conflict = self.version_conflict(con)
            if conflict:
                return self._not_sent("skipped", conflict)
            found = self.changes(con)
            if not (found["data"] or found["metadata"]):
                return self._not_sent("unchanged", f"{doi} is up to date")

            old_version = self.meta.get("version")
            new_version = next_version(old_version, bool(found["data"]))
            frozen_at = found["frozen_at"]
            if found["snapshot"]:
                frozen_at = self.freeze_data(force=True, con=con)

            attributes = dict(self.data)
            attributes["sizes"] = neo_size(con, self)
            attributes["version"] = new_version
            # The year of first publication does not move with later versions.
            if self.meta.get("publicationYear"):
                attributes["publicationYear"] = str(self.meta["publicationYear"])
            # OpenAlex is rate limited: keep existing topics if none came back.
            if not any(s.get("subjectScheme") == OPENALEX for s in attributes["subjects"]):
                attributes["subjects"] = attributes["subjects"] + [
                    s for s in self.meta.get("subjects", [])
                    if s.get("subjectScheme") == OPENALEX
                ]
            if self.schema is not None:
                jsonschema.validate(instance=attributes, schema=self.schema)
            else:
                schema45.validator.validate(attributes)

            # Written before the send, so a database problem stops it from happening.
            with con.cursor() as cur:
                cur.execute(
                    self._INSERT_DOI_HISTORY_,
                    {
                        "doi": doi,
                        "datasetid": self.datasetid,
                        "mode": self.dataciteMode.name,
                        "version": new_version,
                        "change_type": "data" if found["data"] else "metadata",
                        "meta": Json(attributes),
                        "frozen_at": frozen_at,
                    },
                )
            account = self.client.mode(self.dataciteMode)
            modifier = requests.put(
                self.dataciteMode.value + doi,
                headers={"Content-Type": "application/vnd.api+json"},
                auth=(account.get("username"), account.get("pw")),
                data=dumps({"data": {"type": "dois", "attributes": attributes}}),
                timeout=60,
            )
            if modifier.status_code != 200:
                raise requests.RequestException(f"Failed to modify DOI: {modifier.text}")
            con.commit()
        finally:
            con.close()  # Anything uncommitted is rolled back.

        return {
            "action": "updated",
            "doi": doi,
            "old_version": old_version,
            "new_version": new_version,
            "message": f"Successfully updated DOI {doi} from v{old_version} to v{new_version}",
        }

    def _not_sent(self, action: str, reason: str) -> dict:
        version = self.meta.get("version") if self.meta else None
        return {
            "action": action,
            "doi": (self.identifiers or {}).get("identifier"),
            "old_version": version,
            "new_version": version,
            "version": version,
            "message": f"Nothing sent: {reason}",
        }

    def get_activity(self):
        """_Pull in the DataCite DOI activity_
        If the dataset has a prior identifier, then we request this history
        of that dataset from DataCite and add it to the `activity` property.
        """
        if self.identifiers:
            self.activity = activity(
                doi=self.identifiers.get("identifier"), base_url=self.dataciteMode.value
            )
        else:
            self.activity = []

    def mint_doi(self, force: bool = False):
        """Mint or update a DOI for this dataset.

        Args:
            force (bool): If True, publish even if the dataset was submitted less than 2 days ago.

        Returns:
            dict: {
                "action": str,  # "published", "updated", "skipped"
                "doi": str,     # The DOI identifier
                "version": str, # Version number
                "message": str  # Human-readable description
            }
        """

        assert self.client is not None, (
            "Must call set_user() before minting. Use neotomadoi.credentials() to set credentials."
        )
        assert self.data.get("creators") is not None, (
            "Must call update() before minting to populate metadata"
        )

        self._check_data_state("mint_doi()")

        # Establish readiness BEFORE freezing. `doi.frozen` is write-once — the
        # insert is guarded by `is_frozen()` and an ON CONFLICT DO NOTHING, and
        # freeze_data() warns that it "must be overridden manually" — so whatever
        # is frozen now is what the DOI describes forever. Freezing a dataset
        # whose owner has not finished submitting it would permanently attach a
        # stale snapshot to the DOI it eventually receives.
        submitted = self._submission_dates()

        # If we're `minting` but the dataset already has a DOI, then we need to update.
        # This comes before freezing: update_doi() decides whether to freeze.
        if self.identifiers:
            self.get_meta()
            if self.meta.get("isActive", False) or self.dataciteMode.name == "prod":
                return self.update_doi()
            return self._not_sent("skipped", "DOI already exists and is inactive in test mode")

        # A permanent second DOI must never come from a prefix mismatch.
        if self.dataciteMode.name == "prod" and self.doi_rows:
            return self._not_sent("skipped", "dataset already has a DOI in ndb.datasetdoi")

        if not self.is_frozen():
            print(f"Dataset {self.datasetid} not frozen. Freezing now...")
            self.freeze_data()

        _ = self.validate()

        payload = {"type": "dois", "attributes": self.data}

        if self.dataciteMode.name == "prod":
            date = submitted[0]
            if datetime.now() - date > timedelta(days=2):
                payload["attributes"]["event"] = "publish"
            elif force:
                print(f"Warning: Dataset {self.datasetid} was submitted less than 2 days ago. Force publishing.")
                payload["attributes"]["event"] = "publish"
            else:
                print(f"Warning: Dataset {self.datasetid} was submitted less than 2 days ago. "
                      f"DOI will be drafted, not published. Use -f to force publish.")
        payload["attributes"]["prefix"] = self.client.mode(self.dataciteMode).get(
            "handle"
        )
        payload["attributes"]["url"] = (
            f"https://data.neotomadb.org/datasets/{self.datasetid}"
        )
        payload["attributes"]["version"] = "1.0"
        try:
            created = requests.post(
                self.dataciteMode.value,
                headers={"Content-Type": "application/vnd.api+json"},
                auth=(
                    self.client.mode(self.dataciteMode).get("username"),
                    self.client.mode(self.dataciteMode).get("pw"),
                ),
                data=dumps({"data": payload}),
            )
            if created.status_code != 201:
                raise requests.RequestException(f"Failed to create DOI: {created.text}")
            else:
                # self.meta = created.json().get('data').get('attributes')
                self.identifiers = {
                    "identifier": created.json().get("data").get("id"),
                    "identifierType": "DOI",
                }
                if self.dataciteMode.name == "prod":
                    try:
                        self.get_meta()
                    except Exception as e:
                        print("Failing from get_meta()")
                        print(self.identifiers)
                        print(e)

                    _ = self._save_doi_to_database()

                    self.get_activity()
        except Exception:
            raise ValueError("Could not mint the dataset.")

        return {
            "action": "published",
            "doi": self.identifiers.get("identifier"),
            "version": "1.0",
            "message": f"Successfully minted DOI {self.identifiers.get('identifier')}",
        }

    def _save_doi_to_database(self) -> bool:
        """_Add the DOI into the database and associate it with the DatasetID_

        The ndb.datasetdoi table associates a DOI with a given dataset. It helps us keep track
        of DOIs and also keep track of when the DOIs were minted. It provides a quick
        lookup table for queries.

        Returns:
            _bool_: _A True/False value indicating whether the function has executed as
            expected. Returns True when a value is explicitly added to the database.
            A False is returned if the value does not need to be added, and an
            error is raised if there is a failure adding the record._

        Raises:
            psycopg2.Error: If database operation fails
        """
        # We only add to the table if we're in DataCite production mode, or
        # if the database is in Tank mode (in which case we can add whatever).
        if not (self.dataciteMode.name == "prod" or self.databaseMode.name == "tank"):
            return False  # Explicitly skipped

        con = neo_connect(tank=(self.databaseMode.name == "tank"))

        with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            _ = cur.execute(
                self._INSERT_DOI_DATASET_,
                {
                    "datasetid": self.datasetid,
                    "identifier": self.identifiers.get("identifier"),
                    "publish": True,
                },
            )
            con.commit()
        return True

    def _update_doi_meta(self):
        """Update the DOI metadata entry in the Neotoma Database, including the JSON metadata and the DOI.

        This helps us keep track of any changes in the dataset DOI over longer terms without having to use the
        DataCite API over and over again. We can also perform analysis on the datasets to see how they're changing
        and what kinds of changes we're managing.

        Returns:
            _bool_: _Returns True when the statement has completed._

        Raises:
            psycopg2.Error: If database operation fails
        """
        try:
            con = neo_connect(tank=(self.databaseMode.name == "tank"))
            with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                _ = cur.execute(
                    self._INSERT_DOI_METADATA_,
                    {
                        "meta": Json(self.meta),
                        "datasetid": self.datasetid,
                        "doi": self.identifiers.get("identifier"),
                    },
                )
                con.commit()
            return True
        except Exception as e:
            print(e)

    def meta_diff(self) -> list:
        """_Names of the DataCite properties that differ from the published record._"""
        return metadata_changes(self.meta, self.data)

    def deactivate(self):
        if self.identifiers:
            self.update_doi()
        else:
            outcome = None
            try:
                outcome = self.validate()
            except Exception:
                outcome = True
            if outcome:
                print("Validation error. Check with the `validate()` method.")
                return None
        payload = {"type": "dois", "attributes": self.data}
        payload["attributes"]["event"] = "hide"
        payload["attributes"]["prefix"] = self.client.get("prefix")
        payload["attributes"]["url"] = (
            f"https://data.neotomadb.org/datasets/{self.datasetid}"
        )
        payload["attributes"]["version"] = "1.0"
        try:
            created = requests.put(
                self.dataciteMode.value,
                headers={"Content-Type": "application/vnd.api+json"},
                auth=(self.client.get("username"), self.client.get("password")),
                data=dumps(f"{'data': {payload}}"),
            )
            if created.status_code != 200:
                raise requests.RequestException(f"Failed to create DOI: {created.text}")
            else:
                self.meta = created.json().get("data").get("attributes")
                self.identifiers = [
                    {
                        "identifier": created.json().get("data").get("id"),
                        "identifierType": "DOI",
                    }
                ]
                insertQuery = """INSERT INTO ndb.datasetdoi (datasetid, doi, recdatecreated)
                                 VALUES (%(datasetid)s, %(identifier)s, NOW()::timestamp)
                                 RETURNING datasetid"""
                con = neo_connect(tank=(self.databaseMode.name == "tank"))
                with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                    cur.execute(
                        insertQuery,
                        {
                            "datasetid": self.datasetid,
                            "identifier": self.identifiers[0].get("identifier"),
                        },
                    )
                con.commit()
        except Exception as e:
            print(e)

    def is_frozen(self):
        if self.datasetid:
            con = neo_connect(tank=(self.databaseMode.name == "tank"))
            query = """
                SELECT * FROM doi.frozen
                WHERE datasetid = %(datasetid)s"""
            with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(query, {"datasetid": self.datasetid})
                result = cur.fetchall()
            if result:
                return True
            else:
                return False

    def freeze_data(self, force: bool = False, con=None):
        """_Store a snapshot of the dataset in `doi.frozen`._

        Args:
            force (bool): Add a new snapshot even if one exists. Old ones are kept.
            con: Use this connection and leave committing to the caller.

        Returns:
            The `recdatecreated` of the new snapshot, or None if none was added.
        """
        if not self.datasetid:
            raise ValueError(
                "Dataset must have a valid datasetid and be in Neotoma to freeze the dataset."
            )
        if not force and self.is_frozen():
            warn(
                "This dataset has already been frozen in the database. Use force=True to add a new freeze.",
                UserWarning,
            )
            return None
        own = con is None
        if own:
            con = neo_connect(tank=(self.databaseMode.name == "tank"))
        freeze = """
            INSERT INTO doi.frozen (datasetid, download, recdatecreated)
            SELECT df.datasetid,
                   df.record AS download,
                current_timestamp AS recdatecreated
            FROM doi.doifreeze(ARRAY[%(datasetid)s]) as df
            RETURNING recdatecreated;
        """
        with con.cursor() as cur:
            cur.execute(freeze, {"datasetid": self.datasetid})
            added = cur.fetchone()
        if own:
            con.commit()
        if added:
            print("Dataset frozen.")
            self.data["sizes"] = neo_size(con, self)
        return added[0] if added else None
