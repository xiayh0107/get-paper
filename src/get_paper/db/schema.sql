PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS papers (
  id TEXT PRIMARY KEY,
  citekey TEXT UNIQUE,
  title TEXT NOT NULL,
  abstract TEXT,
  abstract_source TEXT NOT NULL DEFAULT 'missing',
  publication_year INTEGER,
  source_title TEXT,
  document_type TEXT,
  citation_count INTEGER,
  is_oa INTEGER NOT NULL DEFAULT 0,
  oa_status TEXT,
  oa_url TEXT,
  license TEXT,
  is_stub INTEGER NOT NULL DEFAULT 0,
  raw_source TEXT NOT NULL DEFAULT 'openalex',
  referenced_ids_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_identifiers (
  paper_id TEXT NOT NULL,
  id_type TEXT NOT NULL,
  id_value TEXT NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY (id_type, id_value),
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS authors (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  orcid TEXT,
  openalex_author_id TEXT,
  scopus_author_id TEXT
);

CREATE TABLE IF NOT EXISTS affiliations (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  country TEXT,
  ror TEXT,
  openalex_affiliation_id TEXT,
  scopus_affiliation_id TEXT
);

CREATE TABLE IF NOT EXISTS paper_authors (
  paper_id TEXT NOT NULL,
  author_id TEXT NOT NULL,
  affiliation_id TEXT,
  author_order INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (paper_id, author_id),
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
  FOREIGN KEY (author_id) REFERENCES authors(id) ON DELETE CASCADE,
  FOREIGN KEY (affiliation_id) REFERENCES affiliations(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS citation_edges (
  citing_paper_id TEXT NOT NULL,
  cited_paper_id TEXT NOT NULL,
  source TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (citing_paper_id, cited_paper_id, source),
  FOREIGN KEY (citing_paper_id) REFERENCES papers(id) ON DELETE CASCADE,
  FOREIGN KEY (cited_paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sync_runs (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  run_type TEXT NOT NULL DEFAULT 'sync',
  source TEXT NOT NULL,
  query TEXT NOT NULL,
  config_hash TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  metrics_json TEXT NOT NULL DEFAULT '{}',
  warnings_json TEXT NOT NULL DEFAULT '[]',
  errors_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS api_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  api_name TEXT NOT NULL,
  request_count INTEGER NOT NULL,
  quota_limit INTEGER,
  quota_remaining INTEGER,
  quota_reset_epoch INTEGER,
  recorded_at TEXT NOT NULL,
  FOREIGN KEY (run_id) REFERENCES sync_runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS extractions (
  id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  model TEXT NOT NULL,
  content_json TEXT NOT NULL,
  confidence REAL,
  reviewed_by_human INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paper_decisions (
  paper_id TEXT PRIMARY KEY,
  tier TEXT NOT NULL DEFAULT 'skim',
  read_status TEXT NOT NULL DEFAULT 'unread',
  relevance_score REAL NOT NULL DEFAULT 0.0,
  score_breakdown_json TEXT NOT NULL DEFAULT '{}',
  decision_reason TEXT NOT NULL DEFAULT '',
  decided_by TEXT NOT NULL DEFAULT 'rule',
  updated_at TEXT NOT NULL,
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dedup_candidates (
  id TEXT PRIMARY KEY,
  paper_id_a TEXT NOT NULL,
  paper_id_b TEXT NOT NULL,
  match_level TEXT NOT NULL,
  similarity_score REAL NOT NULL,
  reason_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'needs_review',
  created_at TEXT NOT NULL,
  resolved_at TEXT,
  FOREIGN KEY (paper_id_a) REFERENCES papers(id) ON DELETE CASCADE,
  FOREIGN KEY (paper_id_b) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paper_fulltexts (
  paper_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'none',
  access_type TEXT NOT NULL DEFAULT 'none',
  content_format TEXT NOT NULL DEFAULT 'none',
  local_path TEXT,
  pdf_path TEXT,
  sha256 TEXT,
  char_count INTEGER NOT NULL DEFAULT 0,
  entitlement_note TEXT NOT NULL DEFAULT '',
  fetched_at TEXT NOT NULL,
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_paper_identifiers_paper_id ON paper_identifiers(paper_id);
CREATE INDEX IF NOT EXISTS idx_papers_year ON papers(publication_year);
CREATE INDEX IF NOT EXISTS idx_papers_citekey ON papers(citekey);
CREATE INDEX IF NOT EXISTS idx_paper_authors_author ON paper_authors(author_id);
CREATE INDEX IF NOT EXISTS idx_citation_edges_cited ON citation_edges(cited_paper_id);
CREATE INDEX IF NOT EXISTS idx_extractions_paper_schema ON extractions(paper_id, schema_name);
CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON sync_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_dedup_candidates_status ON dedup_candidates(status);
CREATE INDEX IF NOT EXISTS idx_paper_fulltexts_status ON paper_fulltexts(status);

CREATE TABLE IF NOT EXISTS verification_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  paper_id TEXT NOT NULL,
  citekey TEXT NOT NULL DEFAULT '',
  doi TEXT,
  attempted_url TEXT,
  candidate_urls_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  reason TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(paper_id, attempted_url),
  FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_verification_queue_status ON verification_queue(status);
