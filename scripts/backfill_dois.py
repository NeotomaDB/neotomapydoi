"""Mint the DOI backlog that aged out of the scheduled minter's selection window.

`src/neotomadoi/sql/ds_timeslice.sql` bounds candidates on both sides:

    AND ds.recdatecreated > NOW() - INTERVAL %(interval)s   -- default '2 WEEKS'
    AND ds.recdatecreated < NOW() - INTERVAL '2 DAYS'

so a dataset is eligible for about twelve days and then becomes permanently
invisible to the scheduled run. Anything whose window closed before it was
minted stays unminted forever. This script selects on the same predicates with
that window inverted -- everything *older* than two weeks -- and drives
`ndbdoi.py` over the result in chunks. The scheduled run keeps the newer side,
so the two never contend for the same dataset.

That query is deliberately inlined here rather than parameterised out of
`ds_timeslice.sql`: the scheduled run's behaviour must not change as a side
effect of a one-off backfill.

Usage, in the order these should actually be run:

    python scripts/backfill_dois.py --dry-run
    python scripts/backfill_dois.py --mint --limit 10
    python scripts/backfill_dois.py --mint

Everything a run produces lands under `--workdir` (default `backfill/`):

    backfill/manifest.json                 the pinned dataset list for the campaign
    backfill/progress.jsonl                per-chunk outcome and log/database audit
    backfill/minted.jsonl                  flat dataset -> DOI index across all chunks
    backfill/logs_<run>/chunkNNNN/
        sandbox_<ts>_published.log         ndbdoi.py's own per-dataset records
        sandbox_transcript.log             the stdout commentary for that pass
        mint_<ts>_published.log            the production mint's records
        mint_<ts>_errored.log              failures, if any
        mint_transcript.log

`--ship-logs` additionally uploads each chunk to S3 through
`scripts/ship_logs.py` as that chunk finishes, so a run that is killed part-way
still leaves every completed chunk's logs off the machine.

`--dry-run` (the default) is the only genuinely side-effect-free mode. Note that
a sandbox pass is *not* side-effect-free: `mint_doi()` freezes before it checks
mode, and `doi.frozen` is write-once, so a gate pass permanently commits the
snapshot the DOI will describe. That is why this script runs the gate and the
production mint together per chunk rather than rehearsing the whole backlog
through the sandbox first -- a February run did exactly that and left 824
datasets frozen but unminted.
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from neotomadoi import neo_connect  # noqa: E402
from ship_logs import ship_logs  # noqa: E402

# `ds_timeslice.sql`'s predicates, with its `recdatecreated` window inverted
# rather than merely widened. The scheduled run takes everything newer than two
# weeks; this takes everything older. The two sets are disjoint by construction,
# so a long backfill cannot race a Mon/Wed/Fri scheduled run into minting the
# same dataset twice, and a dataset still inside its normal window is left to
# the scheduler rather than pulled forward by the backfill.
#
# Removing the window entirely would also be safe against double-minting --
# `dsdoi.doi IS NULL` excludes anything already minted -- but would not be safe
# against two concurrent processes selecting the same row before either writes.
#
# The 2-day submission hold in `ds_timeslice.sql` is subsumed: two weeks is
# longer, so nothing selected here is within two days of creation.
_BACKLOG_QUERY = """
    SELECT DISTINCT ds.datasetid
    FROM ndb.datasets AS ds
    LEFT JOIN ndb.datasetdoi AS dsdoi ON dsdoi.datasetid = ds.datasetid
    LEFT JOIN ndb.samples AS smp ON smp.datasetid = ds.datasetid
    WHERE NOT ds.datasettypeid = 1
      AND dsdoi.doi IS NULL
      AND smp.datasetid IS NOT NULL
      AND ds.recdatecreated < NOW() - INTERVAL '2 WEEKS'
      AND EXISTS (SELECT 1 FROM ndb.datasetsubmissions AS dsub
                  WHERE dsub.datasetid = ds.datasetid
                    AND dsub.submissiondate IS NOT NULL)
      {database_clause}
    ORDER BY ds.datasetid;
"""

# `mint_doi()` refuses a dataset with no submission date, raising DatasetNotReady
# on the grounds that its owner has not finished submitting it. Selecting such a
# dataset anyway means `ndbdoi.py` writes no log line for it at all -- neither
# published nor errored -- which is how twelve of them ended up counted as
# processed by chunks that exited cleanly. Excluding them here keeps the two
# definitions of "ready" in one place, and they re-enter the backlog by
# themselves once a submission date appears.
_NOT_READY_QUERY = """
    SELECT DISTINCT ds.datasetid
    FROM ndb.datasets AS ds
    LEFT JOIN ndb.datasetdoi AS dsdoi ON dsdoi.datasetid = ds.datasetid
    LEFT JOIN ndb.samples AS smp ON smp.datasetid = ds.datasetid
    WHERE NOT ds.datasettypeid = 1
      AND dsdoi.doi IS NULL
      AND smp.datasetid IS NOT NULL
      AND ds.recdatecreated < NOW() - INTERVAL '2 WEEKS'
      AND NOT EXISTS (SELECT 1 FROM ndb.datasetsubmissions AS dsub
                      WHERE dsub.datasetid = ds.datasetid
                        AND dsub.submissiondate IS NOT NULL)
      {database_clause}
    ORDER BY ds.datasetid;
"""

_DATABASE_CLAUSE = """
      AND EXISTS (SELECT 1 FROM ndb.datasetdatabases AS dd
                  WHERE dd.datasetid = ds.datasetid
                    AND dd.databaseid = %(databaseid)s)
"""

_MONTH_QUERY = """
    SELECT to_char(ds.recdatecreated, 'YYYY-MM') AS ym, count(*)
    FROM ndb.datasets AS ds
    WHERE ds.datasetid = ANY(%(ids)s)
    GROUP BY 1 ORDER BY 1;
"""


def select_backlog(con, databaseid: int | None) -> list[int]:
    clause = _DATABASE_CLAUSE if databaseid is not None else ""
    query = _BACKLOG_QUERY.format(database_clause=clause)
    params = {"databaseid": databaseid} if databaseid is not None else {}
    with con.cursor() as cur:
        cur.execute(query, params)
        return [row[0] for row in cur.fetchall()]


def not_ready_backlog(con, databaseid: int | None) -> list[int]:
    """Backlog datasets excluded only because they have no submission date."""
    clause = _DATABASE_CLAUSE if databaseid is not None else ""
    query = _NOT_READY_QUERY.format(database_clause=clause)
    params = {"databaseid": databaseid} if databaseid is not None else {}
    with con.cursor() as cur:
        cur.execute(query, params)
        return [row[0] for row in cur.fetchall()]


def month_breakdown(con, ids: list[int]) -> list[tuple]:
    with con.cursor() as cur:
        cur.execute(_MONTH_QUERY, {"ids": ids})
        return cur.fetchall()


def already_minted(con, ids: list[int]) -> set[int]:
    """Dataset ids that now carry a DOI.

    Checked against the database rather than trusting the progress file alone,
    so a chunk that was interrupted part-way through is not re-attempted for the
    datasets it did finish.
    """
    with con.cursor() as cur:
        cur.execute(
            "SELECT datasetid FROM ndb.datasetdoi WHERE datasetid = ANY(%(ids)s);",
            {"ids": ids},
        )
        return {row[0] for row in cur.fetchall()}


def load_manifest(path: Path) -> list[int] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text())["datasetids"]


def save_manifest(path: Path, ids: list[int], databaseid: int | None) -> None:
    path.write_text(
        json.dumps(
            {
                "created": datetime.now(UTC).isoformat(),
                "databaseid": databaseid,
                "count": len(ids),
                "datasetids": ids,
            },
            indent=2,
        )
    )


# Errors that mean the dataset itself cannot produce valid DataCite metadata.
# Nothing the minter does will change these -- a site with no coordinates cannot
# yield `geoLocations` -- so they are worth retiring until a curator fixes them.
_CURATION_PATTERNS = (
    "validation failed",
    "is not of type",
    "no submission date",
)


def is_curation_error(error: str) -> bool:
    """Is this a data problem, as opposed to a transient failure?

    Deliberately fails open: anything not recognised as a data problem is
    treated as transient and retried. A dropped SSH tunnel, a DataCite 503 and a
    rate limit all produce errors that say nothing about the dataset, and
    retrying a genuinely broken record merely re-quarantines it -- harmless --
    whereas retiring a sound record hides it forever. Dataset 70764 was lost
    exactly that way: its gate pass died on `connection refused` when the tunnel
    dropped, and it was filed as needing curation despite being perfectly
    mintable.
    """
    lowered = (error or "").lower()
    return any(pattern in lowered for pattern in _CURATION_PATTERNS)


def load_quarantine(path: Path) -> set[int]:
    """Datasets previously quarantined for a genuine data problem.

    Classified from the recorded error text each time rather than trusted from a
    stored flag, so datasets quarantined by an earlier, blunter rule are
    re-examined and released without anyone editing the file.
    """
    if not path.exists():
        return set()
    curation: set[int] = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if is_curation_error(record.get("error", "")):
            curation.add(record["datasetid"])
    return curation


def load_progress(path: Path) -> set[int]:
    """Dataset ids an earlier run retired, and that should not be retried.

    Only quarantined datasets qualify. A chunk exiting zero is *not* evidence
    that every dataset in it was minted: `ndbdoi.py` exits zero when it skips a
    dataset as not-yet-submitted, and its own logs record nothing for such a
    dataset either way. Treating a clean chunk exit as "all done" retired twelve
    unminted datasets permanently, which is exactly the silent disappearance
    this backfill exists to undo.

    So minted-ness is no longer read from this file at all -- `already_minted()`
    asks `ndb.datasetdoi`, which cannot be wrong. This file is a record of what
    happened, plus the quarantine list.
    """
    if not path.exists():
        return set()
    quarantined: set[int] = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        quarantined.update(json.loads(line).get("quarantined", []))
    return quarantined


def record_progress(path: Path, ids: list[int], outcome: str, audit: dict,
                    quarantined: list) -> None:
    with path.open("a", encoding="UTF-8") as handle:
        json.dump(
            {
                "at": datetime.now(UTC).isoformat(),
                "outcome": outcome,
                "datasetids": ids,
                "quarantined": quarantined,
                "audit": audit,
            },
            handle,
        )
        handle.write("\n")


def record_quarantine(path: Path, failures: dict, chunk_dir: Path) -> None:
    """Record datasets the gate rejected, so they are excluded but not forgotten.

    These are data problems, not minting problems -- a dataset whose site has no
    coordinates cannot produce valid DataCite `geoLocations`. Writing them to a
    file keeps the campaign moving while leaving a worklist behind.
    """
    with path.open("a", encoding="UTF-8") as handle:
        for datasetid, error in sorted(failures.items()):
            json.dump(
                {
                    "at": datetime.now(UTC).isoformat(),
                    "datasetid": datasetid,
                    "error": error,
                    "classification": (
                        "curation" if is_curation_error(error) else "transient"
                    ),
                    "chunk": chunk_dir.name,
                },
                handle,
            )
            handle.write("\n")


def write_index(log_dir: Path, destination: Path) -> None:
    """Flatten every chunk's mint log into one dataset -> DOI index.

    The per-chunk logs hold the full DataCite metadata for each dataset, which is
    what you want when investigating one record and far too much when checking a
    4,700-dataset campaign. This is the scannable view over the same data.
    """
    entries = []
    errored = 0
    for chunk_dir in sorted(log_dir.glob("chunk*")):
        for record in read_log_records(chunk_dir, "mint", _SUCCESS_ACTIONS):
            entries.append(
                {
                    "datasetid": record.get("datasetid"),
                    "doi": record.get("doi"),
                    "action": record.get("action"),
                    "version": record.get("version"),
                    "log": str(record["_log"].relative_to(log_dir)),
                }
            )
        errored += len(read_log_records(chunk_dir, "mint", ("errored",)))

    with destination.open("a", encoding="UTF-8") as handle:
        for entry in entries:
            json.dump(entry, handle)
            handle.write("\n")
    print(f"Indexed {len(entries)} minted datasets into {destination}")
    if errored:
        print(f"{errored} datasets are in errored logs and were not minted; "
              f"see {log_dir}/chunk*/mint_*_errored.log")


def run_ndbdoi(ids: list[int], mint: bool, chunk_dir: Path, pass_name: str) -> int:
    """One `ndbdoi.py` invocation over an explicit dataset list.

    `ndbdoi.py` writes its own `<prefix>_<runstart>_<action>.log` files, which is
    where the minted DOIs and their metadata land. It also prints a per-dataset
    running commentary to stdout that those files do not contain -- the header
    naming the database and whether DataCite is in production, and the per-dataset
    ok/skip/fail lines. On a scheduled run that transcript is captured by
    CloudWatch; a local backfill has nothing capturing it, so it is tee'd to a
    transcript file here as well as to the terminal.
    """
    command = [
        sys.executable,
        "-u",  # unbuffered, so the tee'd transcript stays in step with the terminal
        "ndbdoi.py",
        "-d",
        ",".join(str(i) for i in ids),
        "-o",
        str(chunk_dir / pass_name),
    ]
    if mint:
        command.append("-m")
    # `-f/--force` is deliberately never passed: every backlog dataset was
    # submitted months ago, so `mint_doi()`'s 2-day publish gate already passes.

    transcript = chunk_dir / f"{pass_name}_transcript.log"
    with transcript.open("w", encoding="UTF-8") as handle:
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        for line in process.stdout:
            sys.stdout.write(line)
            handle.write(line)
        return process.wait()


# `ndbdoi.py` names its logs `<prefix>_<runstart>_<action>.log`, where the action
# is the one `mint_doi()` returned -- `published` or `updated` on success -- or
# `errored` for the traceback log. A dataset in the errored log was *not* minted,
# so the two must never be pooled: doing so would report every genuine failure as
# "logged as minted but missing from the database".
_SUCCESS_ACTIONS = ("published", "updated")


def read_log_records(chunk_dir: Path, pass_name: str, actions: tuple) -> list[dict]:
    """Every JSON record `ndbdoi.py` wrote for one pass, for the given actions."""
    records = []
    for action in actions:
        for log in sorted(chunk_dir.glob(f"{pass_name}_*_{action}.log")):
            for line in log.read_text(encoding="UTF-8").splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                record["_log"] = log
                records.append(record)
    return records


def logged_datasets(chunk_dir: Path, pass_name: str, actions: tuple = _SUCCESS_ACTIONS) -> set[int]:
    """Dataset ids `ndbdoi.py` recorded for one pass, successes only by default."""
    return {
        record["datasetid"]
        for record in read_log_records(chunk_dir, pass_name, actions)
        if "datasetid" in record
    }


def gate_failures(chunk_dir: Path) -> dict:
    """Datasets the sandbox gate rejected, with the reason `ndbdoi.py` recorded."""
    return {
        record["datasetid"]: record.get("error", "unknown")
        for record in read_log_records(chunk_dir, "sandbox", ("errored",))
        if "datasetid" in record
    }


def process_chunk(ids: list[int], chunk_dir: Path, mint: bool) -> tuple[str, int, dict]:
    """Sandbox gate, then mint exactly the datasets the gate proved good.

    `entrypoint.sh` treats a non-zero gate as fatal, which is right for a
    scheduled run over a handful of fresh datasets: something is wrong, stop and
    email a human. It is wrong for a 4,700-dataset backfill, where a single
    uncurated record would otherwise block every dataset behind it in its chunk.

    So the gate's *exit code* is not the signal here -- its logs are. Datasets in
    the gate's published log have proven their metadata validates and are minted;
    datasets in its errored log are quarantined for curation. A chunk where
    nothing passed is treated as systemic and does stop the campaign, since that
    is a broken run rather than a few broken records.
    """
    chunk_dir.mkdir(parents=True, exist_ok=True)
    gate = run_ndbdoi(ids, mint=False, chunk_dir=chunk_dir, pass_name="sandbox")

    passed = sorted(logged_datasets(chunk_dir, "sandbox"))
    quarantined = gate_failures(chunk_dir)

    if not passed:
        # Nothing validated. Either every record in this chunk is bad or the run
        # itself is broken (credentials, network, database). Not a per-record
        # problem; stop rather than guess.
        return "gate-failed", gate, quarantined

    if not mint:
        return "gate-only", 0, quarantined

    result = run_ndbdoi(passed, mint=True, chunk_dir=chunk_dir, pass_name="mint")
    return ("minted" if result == 0 else "mint-errors"), result, quarantined


def production_prefix(con) -> str | None:
    """The DOI prefix Neotoma's already-minted production DOIs use.

    Read from the database rather than from the `DCITE` credentials so the check
    needs no secret, and so it compares against what production has actually
    been issuing.
    """
    with con.cursor() as cur:
        cur.execute("""
            SELECT split_part(doi, '/', 1) AS prefix, count(*)
            FROM ndb.datasetdoi
            WHERE doi IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC LIMIT 1;
        """)
        row = cur.fetchone()
    return row[0] if row else None


def audit_chunk(con, ids: list[int], chunk_dir: Path) -> dict:
    """Cross-check the mint pass's logs against what actually reached the database.

    A February run left 826 datasets written to a `published` log with no
    corresponding `ndb.datasetdoi` rows -- the logs said one thing and the
    database another, and nobody noticed for seven months. Checking both per
    chunk makes that divergence loud at the point it happens.
    """
    in_logs = logged_datasets(chunk_dir, "mint")
    in_database = already_minted(con, ids)
    errored = logged_datasets(chunk_dir, "mint", ("errored",))

    # A DOI on the sandbox prefix means the "production" pass was not talking to
    # production DataCite -- `_save_doi_to_database()` only writes when
    # `dataciteMode == prod`, so nothing would reach `ndb.datasetdoi` either.
    # That is precisely what happened in February, and it went unnoticed because
    # the log still said "published". Name the cause, not just the symptom.
    expected = production_prefix(con)
    wrong_prefix = []
    if expected:
        wrong_prefix = sorted(
            record["datasetid"]
            for record in read_log_records(chunk_dir, "mint", _SUCCESS_ACTIONS)
            if record.get("doi") and not record["doi"].startswith(f"{expected}/")
        )

    return {
        "expected_prefix": expected,
        "wrong_prefix": wrong_prefix,
        "logged": sorted(in_logs),
        "in_database": sorted(in_database),
        "errored": sorted(errored),
        # Minted according to the logs, absent from the database: the exact
        # divergence the February run left behind.
        "logged_not_in_database": sorted(in_logs - in_database),
        # In the database but not in this chunk's logs. Expected to be empty;
        # a non-empty list means a DOI exists with no local record of minting it.
        "in_database_not_logged": sorted(in_database - in_logs),
        # Neither minted nor errored, so ndbdoi.py never reached a verdict --
        # a dataset skipped as DatasetNotReady, or a chunk that died mid-run.
        "unaccounted_for": sorted(set(ids) - in_logs - in_database - errored),
    }


def parse_args():
    parser = argparse.ArgumentParser(
        prog="backfill_dois",
        description="Mint the DOI backlog that aged out of the 2-week selection window.",
    )
    parser.add_argument(
        "--mint",
        action="store_true",
        help="Publish to production DataCite. Without this the script only reports.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Select and report only; never invokes ndbdoi.py. Default when --mint is absent.",
    )
    parser.add_argument("--database", type=int, default=None,
                        help="Restrict to one constituent database id (e.g. 41).")
    parser.add_argument("--chunk", type=int, default=50,
                        help="Datasets per ndbdoi.py invocation. Default 50.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Stop after this many datasets. Use for the first live chunk.")
    parser.add_argument("--delay", type=float, default=5.0,
                        help="Seconds to pause between chunks. Default 5.")
    parser.add_argument("--max-failures", type=int, default=3,
                        help="Abort after this many failing chunks in a row. Default 3.")
    parser.add_argument("--workdir", type=Path, default=REPO_ROOT / "backfill",
                        help="Where the manifest, progress file and logs are kept.")
    parser.add_argument("--refresh-manifest", action="store_true",
                        help="Re-query the backlog and overwrite an existing manifest.")
    parser.add_argument("--retry-quarantined", action="store_true",
                        help="Also retry datasets previously quarantined for curation, "
                             "e.g. after their data has been fixed.")
    parser.add_argument("--ship-logs", action="store_true",
                        help="Upload each chunk's logs to S3 as it finishes, via "
                             "scripts/ship_logs.py. Needs DOI_LOG_BUCKET and AWS "
                             "credentials; a no-op without them.")
    return parser.parse_args()


def main(args):
    con = neo_connect(tank=False)
    args.workdir.mkdir(parents=True, exist_ok=True)
    manifest_path = args.workdir / "manifest.json"
    progress_path = args.workdir / "progress.jsonl"

    ids = None if args.refresh_manifest else load_manifest(manifest_path)
    if ids is None:
        ids = select_backlog(con, args.database)
        if not args.dry_run and args.mint:
            save_manifest(manifest_path, ids, args.database)
            print(f"Manifest written: {manifest_path}")
    else:
        print(f"Manifest loaded: {manifest_path}")

    scope = f"database {args.database}" if args.database else "all databases"
    print(f"Backlog in {scope}: {len(ids)} datasets")
    if not ids:
        return 0

    print("\nBy month created:")
    for ym, count in month_breakdown(con, ids):
        print(f"  {ym}  {count}")

    minted = already_minted(con, ids)
    quarantined_before = load_quarantine(args.workdir / "needs_curation.jsonl")
    if args.retry_quarantined:
        quarantined_before = set()
    remaining = [i for i in ids if i not in minted and i not in quarantined_before]
    print(f"\nAlready minted (ndb.datasetdoi): {len(minted)}")
    if quarantined_before:
        print(f"Quarantined for curation: {len(quarantined_before)}")
    print(f"Remaining: {len(remaining)}")

    not_ready = not_ready_backlog(con, args.database)
    if not_ready:
        print(f"Excluded, no submission date yet: {len(not_ready)}")
        print(f"  {not_ready if len(not_ready) <= 20 else str(not_ready[:20]) + ' ...'}")

    if args.limit is not None:
        remaining = remaining[: args.limit]
        print(f"Limited this run to: {len(remaining)}")

    if args.dry_run or not args.mint:
        print("\nDry run - nothing invoked. Re-run with --mint to publish.")
        return 0

    runstart = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    log_dir = args.workdir / f"logs_{runstart}"
    log_dir.mkdir(parents=True, exist_ok=True)
    print(f"\nLogs: {log_dir}")

    consecutive_failures = 0
    for start in range(0, len(remaining), args.chunk):
        batch = remaining[start : start + args.chunk]
        index = start // args.chunk + 1
        chunk_dir = log_dir / f"chunk{index:04d}"
        print("-" * 60)
        print(f"Chunk {index}: datasets {batch[0]}-{batch[-1]} ({len(batch)})")

        outcome, code, quarantined = process_chunk(batch, chunk_dir, mint=True)

        attempted = [i for i in batch if i not in quarantined]
        audit = audit_chunk(con, attempted, chunk_dir) if outcome != "gate-failed" else {}
        record_progress(progress_path, attempted, outcome, audit, sorted(quarantined))
        if quarantined:
            record_quarantine(args.workdir / "needs_curation.jsonl", quarantined, chunk_dir)
        print(f"Chunk {index}: {outcome} (exit {code})")
        if quarantined:
            print(f"  {len(quarantined)} quarantined for curation: {sorted(quarantined)}")

        if audit:
            print(f"  logged {len(audit['logged'])}, "
                  f"in ndb.datasetdoi {len(audit['in_database'])}")
            # The February failure mode: logs report success, the database has
            # nothing. Never silent.
            if audit["logged_not_in_database"]:
                print("  WARNING: logged as minted but absent from ndb.datasetdoi: "
                      f"{audit['logged_not_in_database']}")
            if audit["in_database_not_logged"]:
                print("  WARNING: in ndb.datasetdoi but missing from the logs: "
                      f"{audit['in_database_not_logged']}")
            if audit.get("wrong_prefix"):
                print(f"  WARNING: {len(audit['wrong_prefix'])} DOIs are not on the "
                      f"production prefix {audit['expected_prefix']} - this pass was "
                      "not published to production DataCite.")
            if audit.get("errored"):
                print(f"  {len(audit['errored'])} errored: {audit['errored']}")
            if audit.get("unaccounted_for"):
                print(f"  {len(audit['unaccounted_for'])} unaccounted for "
                      f"(skipped or not reached): {audit['unaccounted_for']}")

        # Ship each chunk as it finishes rather than at the end, so an aborted or
        # killed run still leaves every completed chunk's logs in S3.
        if args.ship_logs:
            ship_logs(str(chunk_dir), f"backfill/{runstart}/chunk{index:04d}")

        if outcome == "gate-failed":
            print("Sandbox gate failed - stopping the campaign. Nothing was published "
                  "for this chunk; inspect the errored log before continuing.")
            print(f"Logs for this chunk: {chunk_dir}")
            return 1

        if outcome == "mint-errors":
            consecutive_failures += 1
            if consecutive_failures >= args.max_failures:
                print(f"{consecutive_failures} failing chunks in a row - stopping.")
                print(f"Logs: {log_dir}")
                return 1
        else:
            consecutive_failures = 0

        if start + args.chunk < len(remaining):
            time.sleep(args.delay)

    print("-" * 60)
    write_index(log_dir, args.workdir / "minted.jsonl")
    curation = args.workdir / "needs_curation.jsonl"
    if curation.exists():
        count = len([l for l in curation.read_text().splitlines() if l.strip()])
        print(f"{count} datasets quarantined for curation: {curation}")
    print(f"Backfill run complete. Logs: {log_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))
