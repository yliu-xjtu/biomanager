-- PDF文件表
CREATE TABLE IF NOT EXISTS pdf_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    filename TEXT,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    parse_status TEXT DEFAULT 'pending' CHECK(parse_status IN ('pending', 'success', 'needs_review', 'needs_ocr', 'failed')),
    parse_error TEXT,
    added_at REAL DEFAULT (strftime('%s', 'now')),
    last_scanned_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 文献元数据表
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    authors TEXT,
    year INTEGER,
    venue TEXT,
    doi TEXT UNIQUE,
    url TEXT,
    entry_type TEXT DEFAULT 'article',
    publication_type TEXT DEFAULT 'journal',
    bibtex_key TEXT,
    confidence REAL DEFAULT 0,
    source TEXT DEFAULT 'pdf',
    impact_factor REAL,
    impact_factor_year INTEGER,
    impact_factor_source TEXT,
    volume TEXT,
    issue TEXT,
    pages TEXT,
    abstract TEXT,
    notes TEXT,
    sort_order INTEGER DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
    created_at REAL DEFAULT (strftime('%s', 'now')),
    updated_at REAL DEFAULT (strftime('%s', 'now'))
);

CREATE TABLE IF NOT EXISTS paper_review_confirmations (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL
);

-- PDF与文献关联表
CREATE TABLE IF NOT EXISTS paper_files (
    paper_id INTEGER NOT NULL,
    pdf_file_id INTEGER NOT NULL,
    UNIQUE(paper_id, pdf_file_id),
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
    FOREIGN KEY (pdf_file_id) REFERENCES pdf_files(id) ON DELETE CASCADE
);

-- 用户主动解除关联的 PDF。重扫时只跳过原路径下内容未变的文件。
CREATE TABLE IF NOT EXISTS detached_pdfs (
    pdf_file_id INTEGER PRIMARY KEY REFERENCES pdf_files(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL
);

-- 专利表
CREATE TABLE IF NOT EXISTS patents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    patent_type TEXT DEFAULT '发明',
    patent_number TEXT,
    grant_number TEXT,  -- 授权公告号，如：CN116055099B
    inventors TEXT,
    patentee TEXT,
    application_date TEXT,
    grant_date TEXT,
    abstract TEXT,
    url TEXT,
    file_path TEXT,
    tags TEXT,
    confidence REAL DEFAULT 100,
    sort_order INTEGER DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
    created_at REAL DEFAULT (strftime('%s', 'now')),
    updated_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 专利证书文件表
CREATE TABLE IF NOT EXISTS patent_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    filename TEXT,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    added_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 专利与证书关联表
CREATE TABLE IF NOT EXISTS patent_files_link (
    patent_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    UNIQUE(patent_id, file_id),
    FOREIGN KEY (patent_id) REFERENCES patents(id) ON DELETE CASCADE,
    FOREIGN KEY (file_id) REFERENCES patent_files(id) ON DELETE CASCADE
);

-- 软著表
CREATE TABLE IF NOT EXISTS softwares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    software_name TEXT,
    title TEXT NOT NULL,
    registration_number TEXT,
    version TEXT,
    copyright_holder TEXT,
    development_date TEXT,
    rights_scope TEXT,
    abstract TEXT,
    url TEXT,
    file_path TEXT,
    tags TEXT,
    confidence REAL DEFAULT 100,
    sort_order INTEGER DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
    created_at REAL DEFAULT (strftime('%s', 'now')),
    updated_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 软著证书文件表
CREATE TABLE IF NOT EXISTS software_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    filename TEXT,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    added_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 软著与证书关联表
CREATE TABLE IF NOT EXISTS software_files_link (
    software_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    UNIQUE(software_id, file_id),
    FOREIGN KEY (software_id) REFERENCES softwares(id) ON DELETE CASCADE,
    FOREIGN KEY (file_id) REFERENCES software_files(id) ON DELETE CASCADE
);

-- 期刊影响因子表
CREATE TABLE IF NOT EXISTS journal_impact_factors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    journal_name TEXT UNIQUE NOT NULL,
    impact_factor REAL,
    query_date REAL DEFAULT (strftime('%s', 'now'))
);

-- 标签表
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    color TEXT DEFAULT '#3498db',
    category TEXT DEFAULT 'paper',
    created_at REAL DEFAULT (strftime('%s', 'now'))
);

-- 论文标签关联表
CREATE TABLE IF NOT EXISTS paper_tags (
    paper_id INTEGER NOT NULL,
    tag_id INTEGER NOT NULL,
    UNIQUE(paper_id, tag_id),
    FOREIGN KEY (paper_id) REFERENCES papers(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

-- 专利标签关联表
CREATE TABLE IF NOT EXISTS patent_tags (
    patent_id INTEGER NOT NULL,
    tag_id INTEGER NOT NULL,
    UNIQUE(patent_id, tag_id),
    FOREIGN KEY (patent_id) REFERENCES patents(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

-- 软著标签关联表
CREATE TABLE IF NOT EXISTS software_tags (
    software_id INTEGER NOT NULL,
    tag_id INTEGER NOT NULL,
    UNIQUE(software_id, tag_id),
    FOREIGN KEY (software_id) REFERENCES softwares(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

-- 索引
CREATE INDEX IF NOT EXISTS idx_papers_list ON papers(sort_order, updated_at DESC, id);
CREATE INDEX IF NOT EXISTS idx_patents_list ON patents(sort_order, updated_at DESC, id);
CREATE INDEX IF NOT EXISTS idx_softwares_list ON softwares(sort_order, updated_at DESC, id);
CREATE INDEX IF NOT EXISTS idx_paper_files_pdf ON paper_files(pdf_file_id);
CREATE INDEX IF NOT EXISTS idx_patent_files_file ON patent_files_link(file_id);
CREATE INDEX IF NOT EXISTS idx_software_files_file ON software_files_link(file_id);
CREATE INDEX IF NOT EXISTS idx_pdf_files_sha256 ON pdf_files(sha256);
CREATE INDEX IF NOT EXISTS idx_pdf_files_path ON pdf_files(path);
CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS idx_papers_doi_nocase ON papers(doi COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_papers_title ON papers(title);
CREATE INDEX IF NOT EXISTS idx_papers_publication_type ON papers(publication_type);
CREATE INDEX IF NOT EXISTS idx_patents_number ON patents(patent_number);
CREATE INDEX IF NOT EXISTS idx_softwares_number ON softwares(registration_number);
CREATE INDEX IF NOT EXISTS idx_journal_name ON journal_impact_factors(journal_name);
CREATE INDEX IF NOT EXISTS idx_tags_name ON tags(name);
CREATE INDEX IF NOT EXISTS idx_tags_category ON tags(category);
CREATE INDEX IF NOT EXISTS idx_paper_tags_paper ON paper_tags(paper_id);
CREATE INDEX IF NOT EXISTS idx_paper_tags_tag ON paper_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_patent_tags_patent ON patent_tags(patent_id);
CREATE INDEX IF NOT EXISTS idx_software_tags_software ON software_tags(software_id);

-- PDF全文内容表（用于全文搜索）
CREATE TABLE IF NOT EXISTS pdf_fulltext (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pdf_file_id INTEGER UNIQUE NOT NULL,
    content TEXT,
    indexed_at REAL DEFAULT (strftime('%s', 'now')),
    FOREIGN KEY (pdf_file_id) REFERENCES pdf_files(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pdf_fulltext_file ON pdf_fulltext(pdf_file_id);

-- 资助号独立于可选的项目台账。一篇论文可人工确认没有资助。
CREATE TABLE IF NOT EXISTS output_funding (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER UNIQUE REFERENCES papers(id) ON DELETE CASCADE,
    patent_id INTEGER UNIQUE REFERENCES patents(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    CHECK ((paper_id IS NOT NULL AND patent_id IS NULL AND mode IN ('manual','pdf'))
        OR (paper_id IS NULL AND patent_id IS NOT NULL AND mode IN ('single','legacy')))
);

-- 专利的序号仅用于保留录入顺序，查询时不视为资助位次。
CREATE TABLE IF NOT EXISTS funding_numbers (
    funding_id INTEGER NOT NULL REFERENCES output_funding(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position > 0),
    number TEXT NOT NULL,
    PRIMARY KEY (funding_id, position),
    UNIQUE (funding_id, number COLLATE NOCASE)
);

-- PDF 内容或索引返回的资助号变化时重新比较，保留原文及已处理的决定。
CREATE TABLE IF NOT EXISTS funding_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('pdf','crossref')),
    fingerprint TEXT NOT NULL,
    hits TEXT NOT NULL,
    pending INTEGER NOT NULL CHECK (pending IN (0,1)),
    UNIQUE (paper_id, source, fingerprint)
);
