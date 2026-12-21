-- One row per version of a DOI sent to DataCite. Append only.
-- `frozen_at` is the `doi.frozen.recdatecreated` of the snapshot that version describes.
-- Dev (neotomatank) only for now.
CREATE TABLE IF NOT EXISTS doi.doihistory (
    doi           character varying NOT NULL,
    datasetid     integer NOT NULL,
    datacite_mode text NOT NULL CHECK (datacite_mode IN ('test', 'prod')),
    version       text NOT NULL,
    change_type   text NOT NULL CHECK (change_type IN ('data', 'metadata')),
    meta          jsonb NOT NULL,
    frozen_at     timestamp without time zone NOT NULL,
    sent_at       timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (doi, datacite_mode, version)
);
