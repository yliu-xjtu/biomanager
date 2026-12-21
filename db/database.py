import sqlite3
import os
import logging
import re
from contextlib import closing, contextmanager
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Optional, List, Dict, Any

from core.doi import normalize_doi, valid_doi
from core.paths import attachment_path

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

class Database:
    def __init__(self, db_path: str = "literature.db"):
        self.db_path = db_path
        self.init_db()
    
    def get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    
    @contextmanager
    def connection(self, existing=None):
        if existing is not None:
            # 外层负责提交、回滚和关闭，供论文、附件、关联三步共用同一事务。
            yield existing
            return
        conn = self.get_connection()
        try:
            yield conn
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(f"Database error: {e}")
            raise
        finally:
            conn.close()
    
    def init_db(self):
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        # 先补旧库字段，再建依赖这些字段的索引。迁移任一步失败均回滚。
        migrations = {
            "papers": {
                "impact_factor": "REAL", "volume": "TEXT", "issue": "TEXT", "pages": "TEXT",
                "impact_factor_year": "INTEGER", "impact_factor_source": "TEXT",
                "publication_type": "TEXT DEFAULT 'journal'", "abstract": "TEXT", "notes": "TEXT",
                "sort_order": "INTEGER DEFAULT 0",
            },
            "journal_impact_factors": {"impact_factor": "REAL"},
            "tags": {"category": "TEXT DEFAULT 'paper'"},
            "patents": {"grant_number": "TEXT", "sort_order": "INTEGER DEFAULT 0"},
            "softwares": {"software_name": "TEXT", "sort_order": "INTEGER DEFAULT 0"},
        }
        for table in ("papers", "patents", "softwares"):
            migrations[table]["starred"] = "INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1))"
        with self.connection() as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )}
            if tables and not {"papers", "pdf_files", "paper_files"}.issubset(tables):
                raise ValueError("该文件不是有效的 BioManager 文献库")
            # 已有表先校验无法由迁移补齐的列，避免建索引时掩盖缺列错误。
            with closing(sqlite3.connect(":memory:")) as reference:
                reference.executescript(schema)
                for (table,) in reference.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    if table not in tables:
                        continue
                    required = {r[1] for r in reference.execute(f"PRAGMA table_info({table})")}
                    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                    missing = required - existing - set(migrations.get(table, ()))
                    if missing:
                        raise ValueError(f"数据库中的 {table} 表缺少必需字段：{', '.join(sorted(missing))}")
            statements = ["BEGIN IMMEDIATE;"]
            for table, additions in migrations.items():
                if table not in tables:
                    continue
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in columns:
                        statements.append(f"ALTER TABLE {table} ADD COLUMN {name} {definition};")
            statements.append(schema)
            conn.executescript("\n".join(statements))

    def _list_papers(self, tag_id=None, tag_name=None):
        # 一篇论文可挂接多个文件。列表只显示一行，导出仍保留全部路径。
        sql = """
            SELECT p.*, f.path AS file_path, f.filename AS file_name, f.parse_status, f.sha256
            FROM papers p
            LEFT JOIN paper_files pf ON pf.paper_id = p.id
            LEFT JOIN pdf_files f ON f.id = pf.pdf_file_id
        """
        params = ()
        if tag_id is not None or tag_name is not None:
            sql += " JOIN paper_tags pt ON p.id = pt.paper_id"
            if tag_id is not None:
                sql += " WHERE pt.tag_id = ?"
                params = (tag_id,)
            else:
                sql += " JOIN tags t ON t.id = pt.tag_id WHERE t.name = ?"
                params = (tag_name,)
        sql += " ORDER BY p.sort_order, p.updated_at DESC, p.id, f.id"
        root = os.path.dirname(os.path.abspath(self.db_path))
        papers = []
        with self.connection() as conn:
            cursor = conn.execute(sql, params)
            fields = [column[0] for column in cursor.description]
            path_col = fields.index("file_path")
            name_col = fields.index("file_name")

            def filename(row):
                return row[name_col] or row[path_col].replace("\\", "/").rsplit("/", 1)[-1]

            def is_available(path):
                try:
                    target = attachment_path(root, path) if path else None
                    return bool(target and target.is_file())
                except (OSError, ValueError):
                    # 旧库中的超长或非法路径不应阻止显示其余文件。
                    return False

            # 同一篇论文的结果按附件 ID 相邻排列。收集全部文件名，单附件无需访问磁盘。
            for _, rows in groupby(cursor, itemgetter(fields.index("id"))):
                selected = next(rows)
                selected_name = filename(selected) if selected[path_col] is not None else None
                names = [selected_name] if selected_name is not None else []
                available = False
                for row in rows:
                    if row[path_col] is None:
                        continue
                    names.append(filename(row))
                    available = available or is_available(selected[path_col])
                    if not available:
                        selected, selected_name = row, names[-1]
                record = dict(zip(fields, selected))
                record.update(file_name=selected_name, file_count=len(names), file_names=tuple(names))
                papers.append(record)
        return papers

    def get_all_papers(self) -> List[Dict[str, Any]]:
        return self._list_papers()

    @staticmethod
    def _find_doi(conn, doi):
        # 旧版本将 OpenAlex 返回的完整 URL 存在 doi 列，保留原记录及其关联。
        variants = [prefix + doi for prefix in (
            "", "https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
            "http://dx.doi.org/", "doi:", "doi: ",
        )]
        placeholders = ", ".join("?" for _ in variants)
        found = conn.execute(
            f"SELECT * FROM papers WHERE doi COLLATE NOCASE IN ({placeholders}) "
            "ORDER BY doi = ? DESC, id LIMIT 1", (*variants, doi)
        ).fetchone()
        if found or not valid_doi(doi):
            return found
        # 旧库还可能含有前后空白、DOI : 等非标准前缀。用索引限定到该 DOI
        # 的前缀区间和不以 10. 开头的记录，再比较完整标识符，不能按子串关联。
        # 用 UNION ALL 让 SQLite 分别使用大小写不敏感索引和普通索引。
        target = doi.lower()
        for pid, raw in conn.execute("""
            SELECT id, doi FROM papers WHERE doi COLLATE NOCASE BETWEEN ? AND ?
            UNION ALL SELECT id, doi FROM papers WHERE doi < '10.'
            UNION ALL SELECT id, doi FROM papers WHERE doi >= '10/'
        """, (doi, doi + chr(0x10ffff))):
            if (normalize_doi(raw) or "").lower() == target:
                return conn.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
        return None

    def get_paper_by_doi(self, doi: Optional[str]) -> Optional[Dict[str, Any]]:
        doi = normalize_doi(doi)
        if not doi:
            return None
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            row = self._find_doi(conn, doi)
            return dict(row) if row else None

    def get_paper_by_pdf_path(self, path: str) -> Optional[Dict[str, Any]]:
        return self._linked_paper("path", path)

    def get_paper_by_pdf_sha256(self, sha256: str) -> Optional[Dict[str, Any]]:
        return self._linked_paper("sha256", sha256) if sha256 else None

    def _linked_paper(self, field: str, value: str) -> Optional[Dict[str, Any]]:
        match = {
            "path": "f.path = ?",
            "sha256": ("f.sha256 = ? AND f.parse_status NOT IN ('failed', 'pending') "
                       "AND COALESCE(f.parse_error, '') = ''"),
        }[field]
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(f"""
                SELECT p.*, f.path AS file_path, f.parse_status FROM pdf_files f
                JOIN paper_files pf ON pf.pdf_file_id = f.id
                JOIN papers p ON p.id = pf.paper_id
                WHERE {match} ORDER BY p.id, f.id LIMIT 1
            """, (value,)).fetchone()
            return dict(row) if row else None

    def get_certificate_by_path(self, path: str) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("""
                SELECT 'patent' AS kind, patent_number FROM patents WHERE file_path = ?
                UNION ALL SELECT 'software', NULL FROM softwares WHERE file_path = ? LIMIT 1
            """, (path, path)).fetchone()
            return dict(row) if row else None

    def has_certificate(self, path: str) -> bool:
        return self.get_certificate_by_path(path) is not None

    def get_paper_by_id(self, paper_id: int) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
    
    def get_pdf_by_path(self, path: str) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM pdf_files WHERE path = ?", (path,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def is_detached_pdf(self, pdf_file_id: int, path: str, sha256: str) -> bool:
        with self.connection() as conn:
            return conn.execute("""
                SELECT 1 FROM detached_pdfs
                WHERE pdf_file_id = ? AND path = ? AND sha256 = ? COLLATE NOCASE
            """, (pdf_file_id, path, sha256)).fetchone() is not None
    
    def upsert_pdf_file(self, path: str, sha256: str, size: int, mtime: float, 
                        parse_status: str = 'pending', parse_error: str = None, filename: str = None,
                        *, connection=None) -> int:
        with self.connection(connection) as conn:
            conn.execute("""
                DELETE FROM pdf_fulltext
                WHERE pdf_file_id IN (SELECT id FROM pdf_files WHERE path = ? AND sha256 <> ?)
            """, (path, sha256))
            conn.execute("""
                INSERT INTO pdf_files (path, filename, sha256, size, mtime, parse_status, parse_error, last_scanned_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'))
                ON CONFLICT(path) DO UPDATE SET
                    filename = COALESCE(excluded.filename, filename),
                    sha256 = excluded.sha256,
                    size = excluded.size,
                    mtime = excluded.mtime,
                    parse_status = excluded.parse_status,
                    parse_error = excluded.parse_error,
                    last_scanned_at = strftime('%s', 'now')
            """, (path, filename, sha256, size, mtime, parse_status, parse_error))
            # ON CONFLICT 更新时 lastrowid 不是被更新行的 ID。
            return conn.execute("SELECT id FROM pdf_files WHERE path = ?", (path,)).fetchone()[0]

    def upsert_paper(self, title: str = None, authors: str = None, year: int = None, 
                     venue: str = None, doi: str = None, url: str = None,
                     entry_type: str = 'article', publication_type: str = 'other',
                     bibtex_key: str = None,
                     confidence: float = 0, source: str = 'pdf',
                     volume: str = None, issue: str = None, pages: str = None,
                     *, preserve_existing: bool = False, connection=None) -> int:
        # SQLite UNIQUE 允许多个 NULL，空字符串则会把不同文献当成同一篇。
        doi = normalize_doi(doi)
        with self.connection(connection) as conn:
            if doi:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                conn.row_factory = sqlite3.Row
                existing = self._find_doi(conn, doi)
                if existing:
                    if preserve_existing:
                        return existing['id']
                    doi = existing['doi']
                    # DOI 冲突更新走 SQL UPSERT，同样不能把旧刊的影响因子带到另一刊。
                    changes = {"publication_type": publication_type, "entry_type": entry_type}
                    if venue is not None:
                        changes["venue"] = venue
                    if self._invalidates_impact(existing, changes):
                        self.update_paper(existing['id'], impact_factor=None, connection=conn)
            cursor = conn.execute("""
                INSERT INTO papers (title, authors, year, venue, doi, url, entry_type, publication_type, bibtex_key, confidence, source, volume, issue, pages, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'))
                ON CONFLICT(doi) DO UPDATE SET
                    title = COALESCE(excluded.title, title),
                    authors = COALESCE(excluded.authors, authors),
                    year = COALESCE(excluded.year, year),
                    venue = COALESCE(excluded.venue, venue),
                    url = COALESCE(excluded.url, url),
                    entry_type = COALESCE(excluded.entry_type, entry_type),
                    publication_type = COALESCE(excluded.publication_type, publication_type),
                    bibtex_key = COALESCE(excluded.bibtex_key, bibtex_key),
                    confidence = MAX(excluded.confidence, confidence),
                    source = excluded.source,
                    volume = COALESCE(excluded.volume, volume),
                    issue = COALESCE(excluded.issue, issue),
                    pages = COALESCE(excluded.pages, pages),
                    updated_at = strftime('%s', 'now')
            """, (title, authors, year, venue, doi, url, entry_type, publication_type, bibtex_key, confidence, source, volume, issue, pages))
            if doi:
                return conn.execute("SELECT id FROM papers WHERE doi = ?", (doi,)).fetchone()[0]
            return cursor.lastrowid

    def link_paper_pdf(self, paper_id: int, pdf_file_id: int, *, connection=None):
        with self.connection(connection) as conn:
            conn.execute("""
                INSERT OR IGNORE INTO paper_files (paper_id, pdf_file_id) VALUES (?, ?)
            """, (paper_id, pdf_file_id))
            conn.execute("DELETE FROM detached_pdfs WHERE pdf_file_id = ?", (pdf_file_id,))
            # 修复早期版本 lastrowid=0 产生的无效关联，仅处理已经成功重新关联的附件。
            conn.execute("""
                DELETE FROM paper_files WHERE paper_id = 0 AND pdf_file_id = ?
                AND NOT EXISTS (SELECT 1 FROM papers WHERE id = 0)
            """, (pdf_file_id,))

    def save_import(self, pdf, *, paper_id=None, fields=None, replace_path=None, created=None,
                    funding_hits=None, trusted_funding=True) -> int:
        """一并保存文献和附件。网络解析及文件读取在进入事务前完成。"""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if paper_id is None and pdf is not None and pdf.get("sha256"):
                # 扫描、拖入或其他进程可能在解析期间已完成入库。持有写锁后再查一次。
                match = conn.execute("""
                    SELECT p.id FROM pdf_files f
                    JOIN paper_files pf ON pf.pdf_file_id = f.id
                    JOIN papers p ON p.id = pf.paper_id
                    WHERE f.sha256 = ? AND f.parse_status NOT IN ('failed', 'pending')
                      AND COALESCE(f.parse_error, '') = ''
                    ORDER BY p.id LIMIT 1
                """, (pdf["sha256"],)).fetchone()
                if match:
                    paper_id = match[0]
            if paper_id is None and pdf and fields and valid_doi(fields.get("doi")):
                # 解析期间可能有其他进程录入了相同 DOI。复查时只用本地题名，不在事务中联网。
                from core.resolver import titles_conflict
                conn.row_factory = sqlite3.Row
                existing = self._find_doi(conn, valid_doi(fields["doi"]))
                if existing and titles_conflict(fields.get("title"), existing["title"]):
                    fields = dict(fields, doi=None, source="review", confidence=0)
                    pdf = dict(pdf, parse_status="needs_review")
                elif existing:
                    paper_id = existing["id"]
            if paper_id is None:
                paper_id = self.upsert_paper(**fields, preserve_existing=True, connection=conn)
                # 只返回本事务新增的记录快照，不把并发导入的已有记录交给后续自动核对。
                if created is not None:
                    conn.row_factory = sqlite3.Row
                    created.update(dict(conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()))
            if pdf is not None:
                pdf_id = self.upsert_pdf_file(**pdf, connection=conn)
                if replace_path and replace_path != pdf["path"]:
                    conn.execute("""
                        DELETE FROM paper_files WHERE paper_id = ?
                        AND pdf_file_id = (SELECT id FROM pdf_files WHERE path = ?)
                    """, (paper_id, replace_path))
                self.link_paper_pdf(paper_id, pdf_id, connection=conn)
                if funding_hits is not None and not pdf.get("parse_error"):
                    from db.funding import record_evidence
                    record_evidence(conn, paper_id, "pdf", pdf["sha256"], funding_hits, trusted=trusted_funding)
            return paper_id

    def unlink_paper_pdfs(self, paper_id: int):
        """删除论文与所有PDF的关联"""
        with self.connection() as conn:
            conn.execute("DELETE FROM paper_files WHERE paper_id = ?", (paper_id,))
    
    @staticmethod
    def _invalidates_impact(row, changes):
        from core.names import normalize_venue
        if (changes.get("publication_type") in ("conference", "book")
                or changes.get("entry_type") in ("inproceedings", "proceedings", "conference")):
            return True
        return ("venue" in changes and normalize_venue(changes["venue"] or "").casefold()
                != normalize_venue(row["venue"] or "").casefold())

    def update_paper(self, paper_id: int, *, connection=None, **kwargs):
        allowed = ['title', 'authors', 'year', 'venue', 'doi', 'url', 'entry_type', 'publication_type', 'bibtex_key', 'confidence', 'source', 'impact_factor', 'volume', 'issue', 'pages', 'abstract', 'notes']
        allowed.extend(("impact_factor_year", "impact_factor_source"))
        kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        if not kwargs:
            return
        if 'doi' in kwargs:
            kwargs['doi'] = normalize_doi(kwargs['doi'])
        with self.connection(connection) as conn:
            if {"venue", "publication_type", "entry_type"} & kwargs.keys():
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT venue FROM papers WHERE id = ?", (paper_id,)).fetchone()
                if row and self._invalidates_impact({"venue": row[0]}, kwargs):
                    kwargs.setdefault("impact_factor", None)
            if "impact_factor" in kwargs:
                kwargs.setdefault("impact_factor_year", None)
                kwargs.setdefault("impact_factor_source", None)
            set_clause = ', '.join(f"{k} = ?" for k in kwargs)
            values = [*kwargs.values(), paper_id]
            if kwargs.get('doi'):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                conn.row_factory = sqlite3.Row
                conflict = self._find_doi(conn, kwargs['doi'])
                if conflict and conflict['id'] != paper_id:
                    raise ValueError("该 DOI 已关联其他论文，请核对后再保存")
            conn.execute(f"UPDATE OR ABORT papers SET {set_clause}, updated_at = strftime('%s', 'now') WHERE id = ?", values)

    def save_paper_edits(self, original, changes, *, tags=None, original_tags=()):
        """只提交编辑过的字段。必要时连同标签一起核对和保存。"""
        pid = original["id"]
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
            # 其他窗口可独立保存摘要、笔记和排序；本表单不会覆盖这些列。
            checked = set(original) - {"abstract", "notes", "sort_order", "updated_at"}
            if not row or any(row[k] != original[k] for k in row.keys() if k in checked):
                raise ValueError("这篇论文已被修改或删除，请重新载入后核对。")
            if tags is not None:
                current = [t["name"] for t in self.get_paper_tags(pid, connection=conn)]
                if current != list(original_tags):
                    raise ValueError("标签已变更，请重新载入后核对。")
                self.set_paper_tags(pid, tags, connection=conn)
            self.update_paper(pid, connection=conn, **changes)
            if "entry_type" in changes:
                self.auto_tag_paper_by_type(pid, entry_type=changes["entry_type"], connection=conn)
            return dict(conn.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone())

    def update_pdf_status(self, pdf_id: int, parse_status: str, parse_error: str = None):
        with self.connection() as conn:
            conn.execute("""
                UPDATE pdf_files SET parse_status = ?, parse_error = ?, last_scanned_at = strftime('%s', 'now')
                WHERE id = ?
            """, (parse_status, parse_error, pdf_id))
    
    def update_pdf_path(self, old_path: str, new_path: str, new_filename: str = None):
        """更新PDF文件路径（重命名后调用）"""
        with self.connection() as conn:
            result = conn.execute("""
                UPDATE pdf_files SET path = ?, filename = COALESCE(?, filename),
                    last_scanned_at = strftime('%s', 'now') WHERE path = ?
            """, (new_path, new_filename, old_path))
            if not result.rowcount:
                raise ValueError("未找到原附件记录，无法更新路径")

    def delete_orphaned_papers(self):
        with self.connection() as conn:
            conn.execute("DELETE FROM papers WHERE id NOT IN (SELECT DISTINCT paper_id FROM paper_files)")
    
    def delete_paper(self, paper_id: int):
        self.delete_items("papers", [{"id": paper_id}])

    def delete_items(self, table, records, *, confirm=None):
        """整批删除已核对的记录。取消返回 None，成功返回删除数量和可选快照路径。"""
        from db.maintenance import library_file, maintenance_transaction, safety_backup

        relations = {
            "papers": ("paper_id", "paper_tags", "paper_files", "pdf_file_id", "pdf_files"),
            "patents": ("patent_id", "patent_tags", "patent_files_link", "file_id", "patent_files"),
            "softwares": ("software_id", "software_tags", "software_files_link", "file_id", "software_files"),
        }
        if table not in relations:
            raise ValueError("无效的记录类型")
        owner, tags, links, file_id, files = relations[table]
        expected = {r["id"]: dict(r) for r in records}
        if not expected or len(expected) != len(records) or None in expected:
            raise ValueError("请选择有效且不重复的记录")

        # 确认期间不持锁。用同一连接的 data_version 检测其他窗口对标签、附件等的修改。
        library = library_file(self)
        with self.connection() as conn:
            revision = conn.execute("PRAGMA data_version").fetchone()[0]
            if confirm is not None and not confirm():
                return None
            with maintenance_transaction(self, extra_tables=(tags, links, files), connection=conn):
                if library != library_file(self) or conn.execute("PRAGMA data_version").fetchone()[0] != revision:
                    raise ValueError("确认期间文献库发生变更，请刷新后重新选择。")

                # 临时表仅本次连接可见，避免大批量操作超过 SQLite 参数上限。
                conn.execute("CREATE TEMP TABLE delete_ids(id INTEGER PRIMARY KEY)")
                conn.executemany("INSERT INTO delete_ids VALUES (?)", ((key,) for key in expected))
                targets = "id IN (SELECT id FROM delete_ids)"
                found = 0
                for row in conn.execute(f"SELECT * FROM {table} WHERE {targets}"):
                    original = expected[row["id"]]
                    if any(row[k] != original[k] for k in row.keys() if k in original):
                        raise ValueError(f"记录 #{row['id']} 已变更，请刷新后重新选择。")
                    found += 1
                if found != len(expected):
                    if not found and confirm is None and len(expected) == 1:
                        return 0, None  # 兼容单条删除接口
                    raise ValueError("部分记录已不存在，请刷新后重新选择。")

                backup = safety_backup(self, "delete") if found > 1 else None
                # 显式清理旧库可能缺少级联约束的关联。仅处理本批附件，绝不删除磁盘文件。
                linked = f"{owner} IN (SELECT id FROM delete_ids)"
                conn.execute(f"CREATE TEMP TABLE delete_files AS SELECT DISTINCT {file_id} AS id "
                             f"FROM {links} WHERE {linked}")
                conn.execute(f"DELETE FROM {tags} WHERE {linked}")
                conn.execute(f"DELETE FROM {links} WHERE {linked}")
                conn.execute(f"DELETE FROM delete_files WHERE EXISTS "
                             f"(SELECT 1 FROM {links} WHERE {file_id} = delete_files.id)")
                if table == "papers":
                    conn.execute("DELETE FROM pdf_fulltext WHERE pdf_file_id IN (SELECT id FROM delete_files)")
                conn.execute(f"DELETE FROM {files} WHERE id IN (SELECT id FROM delete_files)")
                if conn.execute(f"DELETE FROM {table} WHERE {targets}").rowcount != found:
                    raise ValueError("部分记录未删除，已撤销整批操作。")
        return found, backup

    def get_pending_files(self) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM pdf_files WHERE parse_status = 'pending'")
            return [dict(row) for row in cursor.fetchall()]
    
    def get_all_for_export(self) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT p.*, GROUP_CONCAT(f.path, '; ') as file_paths
                FROM papers p
                LEFT JOIN paper_files pf ON p.id = pf.paper_id
                LEFT JOIN pdf_files f ON pf.pdf_file_id = f.id
                GROUP BY p.id
            """)
            return [dict(row) for row in cursor.fetchall()]
    
    def get_journal_impact_factor(self, journal_name: str) -> Optional[Dict[str, Any]]:
        if not journal_name:
            return None
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "SELECT * FROM journal_impact_factors WHERE journal_name = ?",
                (journal_name,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    
    def upsert_journal_impact_factor(self, journal_name: str, impact_factor: float) -> int:
        if not journal_name:
            return 0
        with self.connection() as conn:
            conn.execute("""
                INSERT INTO journal_impact_factors (journal_name, impact_factor, query_date)
                VALUES (?, ?, strftime('%s', 'now'))
                ON CONFLICT(journal_name) DO UPDATE SET
                    impact_factor = excluded.impact_factor,
                    query_date = strftime('%s', 'now')
            """, (journal_name, impact_factor))
            return conn.execute("SELECT id FROM journal_impact_factors WHERE journal_name = ?",
                                (journal_name,)).fetchone()[0]

    def get_all_journals(self) -> List[str]:
        with self.connection() as conn:
            cursor = conn.execute("SELECT DISTINCT venue FROM papers WHERE venue IS NOT NULL AND venue != ''")
            return [row[0] for row in cursor.fetchall()]
    
    def get_papers_without_impact_factor(self) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT p.id, p.venue, p.title
                FROM papers p
                WHERE p.venue IS NOT NULL AND p.venue != ''
                AND (p.impact_factor IS NULL OR p.impact_factor = 0)
            """)
            return [dict(row) for row in cursor.fetchall()]
    
    def update_paper_impact_factor(self, paper_id: int, impact_factor: float):
        self.update_paper(paper_id, impact_factor=impact_factor)
    
    def update_all_papers_impact_factor(self):
        papers = self.get_papers_without_impact_factor()
        updated = 0
        for paper in papers:
            if paper.get('venue'):
                journal_if = self.get_journal_impact_factor(paper['venue'])
                if journal_if and journal_if.get('impact_factor'):
                    self.update_paper_impact_factor(paper['id'], journal_if['impact_factor'])
                    updated += 1
        return updated
    
    # ========== Tag 相关方法 ==========
    
    def get_all_tags(self) -> List[Dict[str, Any]]:
        """获取所有标签"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM tags ORDER BY name")
            return [dict(row) for row in cursor.fetchall()]
    
    def tag_members(self, kind):
        """同一标签可跨类别，筛选器仅加载当前类别的标签及对应主键。"""
        if kind not in ("paper", "patent", "software"):
            raise ValueError("未知的条目类型")
        tags = {}
        with self.connection() as conn:
            for name, item_id in conn.execute(f"""
                SELECT t.name, link.{kind}_id FROM {kind}_tags link
                JOIN tags t ON t.id = link.tag_id
                JOIN {kind}s item ON item.id = link.{kind}_id
            """):
                tags.setdefault(name, set()).add(item_id)
        return tags

    def get_all_paper_tags(self) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("""
                SELECT DISTINCT t.* FROM tags t
                JOIN paper_tags pt ON t.id = pt.tag_id
                ORDER BY t.name
            """)]

    def get_or_create_tag(self, name: str, color: str = '#3498db') -> int:
        """获取或创建标签，返回标签ID"""
        with self.connection() as conn:
            cursor = conn.execute("SELECT id FROM tags WHERE name = ?", (name,))
            row = cursor.fetchone()
            if row:
                return row[0]
            cursor = conn.execute(
                "INSERT INTO tags (name, color) VALUES (?, ?)",
                (name, color)
            )
            return cursor.lastrowid
    
    def delete_tag(self, tag_id: int):
        """删除标签"""
        with self.connection() as conn:
            conn.execute("DELETE FROM paper_tags WHERE tag_id = ?", (tag_id,))
            conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
    
    def get_paper_tags(self, paper_id: int, *, connection=None) -> List[Dict[str, Any]]:
        """获取论文的所有标签"""
        with self.connection(connection) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT t.* FROM tags t
                JOIN paper_tags pt ON t.id = pt.tag_id
                WHERE pt.paper_id = ?
                ORDER BY t.name
            """, (paper_id,))
            return [dict(row) for row in cursor.fetchall()]
    
    def add_tag_to_paper(self, paper_id: int, tag_id: int):
        """给论文添加标签"""
        with self.connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO paper_tags (paper_id, tag_id) VALUES (?, ?)",
                (paper_id, tag_id)
            )
    
    def remove_tag_from_paper(self, paper_id: int, tag_id: int):
        """从论文移除标签"""
        with self.connection() as conn:
            conn.execute(
                "DELETE FROM paper_tags WHERE paper_id = ? AND tag_id = ?",
                (paper_id, tag_id)
            )
    
    def set_paper_tags(self, paper_id: int, tag_names: List[str], *, connection=None):
        """设置论文的标签（替换所有现有标签）"""
        with self.connection(connection) as conn:
            conn.execute("DELETE FROM paper_tags WHERE paper_id = ?", (paper_id,))
            for tag_name in tag_names:
                tag_name = tag_name.strip()
                if tag_name:
                    # 内联 get_or_create_tag 逻辑，避免嵌套连接导致数据库锁定
                    cursor = conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name,))
                    row = cursor.fetchone()
                    if row:
                        tag_id = row[0]
                    else:
                        cursor = conn.execute(
                            "INSERT INTO tags (name, color) VALUES (?, ?)",
                            (tag_name, '#3498db')
                        )
                        tag_id = cursor.lastrowid
                    conn.execute(
                        "INSERT OR IGNORE INTO paper_tags (paper_id, tag_id) VALUES (?, ?)",
                        (paper_id, tag_id)
                    )
    
    def auto_tag_paper_by_type(self, paper_id: int, entry_type: str = None, publication_type: str = None, title: str = None, *, connection=None):
        """根据entry_type或publication_type自动添加期刊/会议标签，根据title添加中文/英文标签"""
        tags_to_add = []
        
        # 1. 期刊/会议标签
        if entry_type:
            if entry_type.lower() in ['article', 'journal']:
                tags_to_add.append(('期刊', '#2ecc71'))
            elif entry_type.lower() in ['inproceedings', 'conference', 'proceedings']:
                tags_to_add.append(('会议', '#9b59b6'))
        
        if not any(t[0] in ['期刊', '会议'] for t in tags_to_add) and publication_type:
            if publication_type.lower() == 'journal':
                tags_to_add.append(('期刊', '#2ecc71'))
            elif publication_type.lower() == 'conference':
                tags_to_add.append(('会议', '#9b59b6'))
        
        # 2. 中文/英文标签（根据标题判断）
        if title:
            # 检测是否包含中文字符
            has_chinese = any('\u4e00' <= c <= '\u9fff' for c in title)
            if has_chinese:
                tags_to_add.append(('中文', '#e74c3c'))
            else:
                tags_to_add.append(('英文', '#3498db'))
        
        if not tags_to_add:
            return
        
        with self.connection(connection) as conn:
            for tag_name, tag_color in tags_to_add:
                # 获取或创建标签
                cursor = conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name,))
                row = cursor.fetchone()
                if row:
                    tag_id = row[0]
                else:
                    cursor = conn.execute(
                        "INSERT INTO tags (name, color, category) VALUES (?, ?, ?)",
                        (tag_name, tag_color, 'paper')
                    )
                    tag_id = cursor.lastrowid
                
                # 检查是否已有该标签
                cursor = conn.execute(
                    "SELECT 1 FROM paper_tags WHERE paper_id = ? AND tag_id = ?",
                    (paper_id, tag_id)
                )
                if not cursor.fetchone():
                    conn.execute(
                        "INSERT INTO paper_tags (paper_id, tag_id) VALUES (?, ?)",
                        (paper_id, tag_id)
                    )
    
    def get_papers_by_tag(self, tag_id: int) -> List[Dict[str, Any]]:
        return self._list_papers(tag_id=tag_id)

    def get_papers_by_tag_name(self, tag_name: str) -> List[Dict[str, Any]]:
        return self._list_papers(tag_name=tag_name)

    # ========== Patent 相关方法 ==========
    
    def get_all_patents(self) -> List[Dict[str, Any]]:
        """获取所有专利"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM patents ORDER BY sort_order ASC, updated_at DESC, id")
            return [dict(row) for row in cursor.fetchall()]
    
    def get_patent_by_id(self, patent_id: int) -> Optional[Dict[str, Any]]:
        """根据ID获取专利"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM patents WHERE id = ?", (patent_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
    
    def existing_patent_number(self, fields, *, connection=None) -> Optional[str]:
        """只比较同类且结构完整的编号。题名相同或两个空值不构成重复。"""
        from core.patent_fields import number_key

        zl = number_key(fields.get("patent_number"))
        cn = number_key(fields.get("grant_number"))
        check_zl = re.fullmatch(r"ZL(?:19|20)[0-9]{2}[1-9][0-9]{7}[0-9X]", zl)
        check_cn = re.fullmatch(r"CN[0-9]{7,9}[BUSYCD]", cn)
        if not (check_zl or check_cn):
            return None
        with self.connection(connection) as conn:
            for old_zl, old_cn in conn.execute("SELECT patent_number, grant_number FROM patents"):
                if check_zl and zl == number_key(old_zl):
                    return f"{zl[:-1]}.{zl[-1]}"
                if check_cn and cn == number_key(old_cn):
                    return cn
        return None

    def import_patent(self, *, created=None, **fields) -> tuple[Optional[int], Optional[str]]:
        """复制前的预检不能排除并发导入，插入前在同一事务内复查。"""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            duplicate = self.existing_patent_number(fields, connection=conn)
            if duplicate:
                return None, duplicate
            pid = self.upsert_patent(**fields, connection=conn)
            if created is not None:
                conn.row_factory = sqlite3.Row
                created.update(dict(conn.execute("SELECT * FROM patents WHERE id=?", (pid,)).fetchone()))
            return pid, None

    def upsert_patent(self, title: str = None, patent_type: str = '发明',
                      patent_number: str = None, grant_number: str = None,
                      inventors: str = None, patentee: str = None,
                      application_date: str = None, grant_date: str = None,
                      abstract: str = None, url: str = None, file_path: str = None,
                      tags: str = None, confidence: float = 100, *, connection=None) -> int:
        """新增专利，保留手动录入行为。"""
        with self.connection(connection) as conn:
            cursor = conn.execute("""
                INSERT INTO patents (title, patent_type, patent_number, grant_number, inventors, patentee,
                    application_date, grant_date, abstract, url, file_path, tags, confidence, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'))
            """, (title, patent_type, patent_number, grant_number, inventors, patentee,
                  application_date, grant_date, abstract, url, file_path, tags, confidence))
            return cursor.lastrowid
    
    def save_certificate_edits(self, kind, original, changes, *, tags=None, original_tags=()):
        """在同一事务内核对并保存证书的修改，返回最新记录和标签。"""
        if kind == "patent":
            update, set_tags = self.update_patent, self.set_patent_tags
        elif kind == "software":
            update, set_tags = self.update_software, self.set_software_tags
        else:
            raise ValueError("未知证书类型")
        record_id = original["id"]
        row_sql = f"SELECT * FROM {kind}s WHERE id = ?"
        tags_sql = (f"SELECT t.name FROM tags t JOIN {kind}_tags link ON t.id = link.tag_id "
                    f"WHERE link.{kind}_id = ? ORDER BY t.name")
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(row_sql, (record_id,)).fetchone()
            # 允许另一窗口独立保存不同字段，避免用旧表单覆盖这些值。
            checked = set(changes) | {"file_path", "created_at"}
            if not row or any(row[key] != original.get(key) for key in checked):
                raise ValueError("证书已被修改或删除，请重新载入后核对。")
            if kind == "patent":
                from core.patent_fields import number_key

                for key in ("patent_number", "grant_number"):
                    proposed = number_key(changes.get(key))
                    if not proposed or proposed == number_key(row[key]):
                        continue
                    other = conn.execute(f"SELECT {key} FROM patents WHERE id <> ?", (record_id,))
                    if any(number_key(r[0]) == proposed for r in other):
                        raise ValueError("该编号已关联其他专利，请检查重复记录。")
            if tags is not None:
                current = [t[0] for t in conn.execute(tags_sql, (record_id,))]
                if current != list(original_tags):
                    raise ValueError("标签已变更，请重新载入后核对。")
            update(record_id, connection=conn, **changes)
            if tags is not None:
                tags = [t.strip() for t in tags if t.strip()]
                set_tags(record_id, tags, connection=conn)
            saved = dict(conn.execute(row_sql, (record_id,)).fetchone())
            names = [t[0] for t in conn.execute(tags_sql, (record_id,))]
            # 旧库中的触发器或 IGNORE 约束可能跳过写入而不抛异常。
            if (any(saved[k] != v for k, v in changes.items())
                    or (tags is not None and set(names) != set(tags))):
                raise ValueError("证书或标签未完整写入，已取消本次修改。")
            return saved, names

    def update_patent(self, patent_id: int, *, connection=None, **kwargs):
        """更新专利字段"""
        allowed = ['title', 'patent_type', 'patent_number', 'grant_number', 'inventors', 'patentee',
                   'application_date', 'grant_date', 'abstract', 'url', 'file_path', 'tags', 'confidence']
        kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        if not kwargs:
            return
        set_clause = ', '.join([f"{k} = ?" for k in kwargs])
        values = list(kwargs.values())
        values.append(patent_id)
        with self.connection(connection) as conn:
            conn.execute(f"UPDATE patents SET {set_clause}, updated_at = strftime('%s', 'now') WHERE id = ?", values)
    
    def delete_patent(self, patent_id: int):
        """删除专利"""
        self.delete_items("patents", [{"id": patent_id}])
    
    # ========== Software 相关方法 ==========
    
    def get_all_softwares(self) -> List[Dict[str, Any]]:
        """获取所有软著"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM softwares ORDER BY sort_order ASC, updated_at DESC, id")
            return [dict(row) for row in cursor.fetchall()]
    
    def get_software_by_id(self, software_id: int) -> Optional[Dict[str, Any]]:
        """根据ID获取软著"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM softwares WHERE id = ?", (software_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
    
    def upsert_software(self, software_name: str = None, title: str = None, registration_number: str = None,
                        version: str = None, copyright_holder: str = None,
                        development_date: str = None, rights_scope: str = None,
                        abstract: str = None, url: str = None, file_path: str = None,
                        tags: str = None, confidence: float = 100) -> int:
        """插入或更新软著"""
        title = title or software_name
        with self.connection() as conn:
            cursor = conn.execute("""
                INSERT INTO softwares (software_name, title, registration_number, version, copyright_holder,
                    development_date, rights_scope, abstract, url, file_path, tags, confidence, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%s', 'now'))
            """, (software_name, title, registration_number, version, copyright_holder,
                  development_date, rights_scope, abstract, url, file_path, tags, confidence))
            return cursor.lastrowid
    
    def update_software(self, software_id: int, *, connection=None, **kwargs):
        """更新软著字段"""
        allowed = ['software_name', 'title', 'registration_number', 'version', 'copyright_holder',
                   'development_date', 'rights_scope', 'abstract', 'url', 'file_path', 'tags', 'confidence']
        kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        if not kwargs:
            return
        set_clause = ', '.join([f"{k} = ?" for k in kwargs])
        values = list(kwargs.values())
        values.append(software_id)
        with self.connection(connection) as conn:
            conn.execute(f"UPDATE softwares SET {set_clause}, updated_at = strftime('%s', 'now') WHERE id = ?", values)
    
    def delete_software(self, software_id: int):
        """删除软著"""
        self.delete_items("softwares", [{"id": software_id}])
    
    # ========== Patent Tag 相关方法 ==========
    
    def get_patent_tags(self, patent_id: int) -> List[Dict[str, Any]]:
        """获取专利的所有标签"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT t.* FROM tags t
                JOIN patent_tags pt ON t.id = pt.tag_id
                WHERE pt.patent_id = ?
                ORDER BY t.name
            """, (patent_id,))
            return [dict(row) for row in cursor.fetchall()]
    
    def add_tag_to_patent(self, patent_id: int, tag_id: int):
        """给专利添加标签"""
        with self.connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO patent_tags (patent_id, tag_id) VALUES (?, ?)",
                (patent_id, tag_id)
            )
    
    def remove_tag_from_patent(self, patent_id: int, tag_id: int):
        """从专利移除标签"""
        with self.connection() as conn:
            conn.execute(
                "DELETE FROM patent_tags WHERE patent_id = ? AND tag_id = ?",
                (patent_id, tag_id)
            )
    
    def set_patent_tags(self, patent_id: int, tag_names: List[str], *, connection=None):
        """设置专利的标签（替换所有现有标签）"""
        with self.connection(connection) as conn:
            conn.execute("DELETE FROM patent_tags WHERE patent_id = ?", (patent_id,))
            for tag_name in tag_names:
                tag_name = tag_name.strip()
                if tag_name:
                    cursor = conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name,))
                    row = cursor.fetchone()
                    if row:
                        tag_id = row[0]
                    else:
                        cursor = conn.execute(
                            "INSERT INTO tags (name, color, category) VALUES (?, ?, ?)",
                            (tag_name, '#e74c3c', 'patent')
                        )
                        tag_id = cursor.lastrowid
                    conn.execute(
                        "INSERT OR IGNORE INTO patent_tags (patent_id, tag_id) VALUES (?, ?)",
                        (patent_id, tag_id)
                    )
    
    def get_patents_by_tag_name(self, tag_name: str) -> List[Dict[str, Any]]:
        """根据标签名获取专利列表"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT p.* FROM patents p
                JOIN patent_tags pt ON p.id = pt.patent_id
                JOIN tags t ON pt.tag_id = t.id
                WHERE t.name = ?
                ORDER BY p.sort_order, p.updated_at DESC, p.id
            """, (tag_name,))
            return [dict(row) for row in cursor.fetchall()]
    
    def get_all_patent_tags(self) -> List[Dict[str, Any]]:
        """获取所有专利相关的标签"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT DISTINCT t.* FROM tags t
                JOIN patent_tags pt ON t.id = pt.tag_id
                ORDER BY t.name
            """)
            return [dict(row) for row in cursor.fetchall()]
    
    # ========== Software Tag 相关方法 ==========
    
    def get_software_tags(self, software_id: int) -> List[Dict[str, Any]]:
        """获取软著的所有标签"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT t.* FROM tags t
                JOIN software_tags st ON t.id = st.tag_id
                WHERE st.software_id = ?
                ORDER BY t.name
            """, (software_id,))
            return [dict(row) for row in cursor.fetchall()]
    
    def add_tag_to_software(self, software_id: int, tag_id: int):
        """给软著添加标签"""
        with self.connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO software_tags (software_id, tag_id) VALUES (?, ?)",
                (software_id, tag_id)
            )
    
    def remove_tag_from_software(self, software_id: int, tag_id: int):
        """从软著移除标签"""
        with self.connection() as conn:
            conn.execute(
                "DELETE FROM software_tags WHERE software_id = ? AND tag_id = ?",
                (software_id, tag_id)
            )
    
    def set_software_tags(self, software_id: int, tag_names: List[str], *, connection=None):
        """设置软著的标签（替换所有现有标签）"""
        with self.connection(connection) as conn:
            conn.execute("DELETE FROM software_tags WHERE software_id = ?", (software_id,))
            for tag_name in tag_names:
                tag_name = tag_name.strip()
                if tag_name:
                    cursor = conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name,))
                    row = cursor.fetchone()
                    if row:
                        tag_id = row[0]
                    else:
                        cursor = conn.execute(
                            "INSERT INTO tags (name, color, category) VALUES (?, ?, ?)",
                            (tag_name, '#f39c12', 'software')
                        )
                        tag_id = cursor.lastrowid
                    conn.execute(
                        "INSERT OR IGNORE INTO software_tags (software_id, tag_id) VALUES (?, ?)",
                        (software_id, tag_id)
                    )
    
    def get_softwares_by_tag_name(self, tag_name: str) -> List[Dict[str, Any]]:
        """根据标签名获取软著列表"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT s.* FROM softwares s
                JOIN software_tags st ON s.id = st.software_id
                JOIN tags t ON st.tag_id = t.id
                WHERE t.name = ?
                ORDER BY s.sort_order, s.updated_at DESC, s.id
            """, (tag_name,))
            return [dict(row) for row in cursor.fetchall()]
    
    def get_all_software_tags(self) -> List[Dict[str, Any]]:
        """获取所有软著相关的标签"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT DISTINCT t.* FROM tags t
                JOIN software_tags st ON t.id = st.tag_id
                ORDER BY t.name
            """)
            return [dict(row) for row in cursor.fetchall()]
    
    # ========== 排序相关方法 ==========
    
    def swap_sort_order(self, table: str, id1: int, id2: int):
        """对调全表中的两个位置。筛选隐藏的条目仍留在原处。"""
        if table not in ("papers", "patents", "softwares"):
            raise ValueError(f"Invalid table: {table}")
        if id1 == id2:
            return False
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(f"""
                SELECT id, sort_order FROM {table} ORDER BY sort_order, updated_at DESC, id
            """).fetchall()
            positions = {item_id: i for i, (item_id, _) in enumerate(rows)}
            if id1 not in positions or id2 not in positions:
                return False
            a, b = positions[id1], positions[id2]
            rows[a], rows[b] = rows[b], rows[a]
            # 旧库及新导入的条目通常有相同的默认序号 0，直接互换不会生效。
            # 首次移动时分配唯一位置，此后只写实际变化的行。
            conn.executemany(
                f"UPDATE {table} SET sort_order = ? WHERE id = ?",
                ((i, item_id) for i, (item_id, order) in enumerate(rows, 1) if order != i),
            )
            return True

    def _move_item(self, table, item_id, current_data, offset):
        if table not in ("papers", "patents", "softwares"):
            raise ValueError(f"Invalid table: {table}")
        for index, item in enumerate(current_data):
            if item["id"] == item_id:
                target = index + offset
                if 0 <= target < len(current_data):
                    return self.swap_sort_order(table, item_id, current_data[target]["id"])
                break
        return False

    def move_item_up(self, table: str, item_id: int, current_data: List[Dict]) -> bool:
        return self._move_item(table, item_id, current_data, -1)

    def move_item_down(self, table: str, item_id: int, current_data: List[Dict]) -> bool:
        return self._move_item(table, item_id, current_data, 1)

    def reset_sort_order(self, table: str):
        """重置表的sort_order为默认顺序（按updated_at DESC）"""
        if table not in ['papers', 'patents', 'softwares']:
            raise ValueError(f"Invalid table: {table}")
        
        with self.connection() as conn:
            # 获取所有记录按updated_at排序
            cursor = conn.execute(f"SELECT id FROM {table} ORDER BY updated_at DESC")
            rows = cursor.fetchall()
            
            # 重新设置sort_order
            for i, row in enumerate(rows):
                conn.execute(f"UPDATE {table} SET sort_order = ? WHERE id = ?", (i, row[0]))
    
    # ========== 统计数据方法 ==========
    
    def get_statistics(self) -> Dict[str, Any]:
        """获取统计数据"""
        stats = {
            'papers': {'total': 0, 'journal': 0, 'conference': 0, 'other': 0},
            'patents': {'total': 0},
            'softwares': {'total': 0},
            'yearly': {},
            'journals': {}
        }
        
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            
            # 论文统计
            cursor = conn.execute("SELECT COUNT(*) as count, publication_type FROM papers GROUP BY publication_type")
            for row in cursor.fetchall():
                pt = row['publication_type'] or 'other'
                stats['papers'][pt] = row['count']
                stats['papers']['total'] += row['count']
            
            # 专利统计
            cursor = conn.execute("SELECT COUNT(*) as count FROM patents")
            stats['patents']['total'] = cursor.fetchone()[0]
            
            # 软著统计
            cursor = conn.execute("SELECT COUNT(*) as count FROM softwares")
            stats['softwares']['total'] = cursor.fetchone()[0]
            
            # 年度统计
            cursor = conn.execute("SELECT year, COUNT(*) as count FROM papers WHERE year IS NOT NULL GROUP BY year")
            for row in cursor.fetchall():
                stats['yearly'][str(row['year'])] = row['count']
            
            # 期刊分布
            cursor = conn.execute("SELECT venue, COUNT(*) as count FROM papers WHERE venue IS NOT NULL AND venue != '' GROUP BY venue ORDER BY count DESC LIMIT 10")
            for row in cursor.fetchall():
                stats['journals'][row['venue']] = row['count']
        
        return stats
    
    # ========== 全文搜索相关方法 ==========
    
    def save_fulltext(self, pdf_file_id: int, content: str):
        """保存PDF全文内容"""
        with self.connection() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO pdf_fulltext (pdf_file_id, content, indexed_at)
                VALUES (?, ?, strftime('%s', 'now'))
            """, (pdf_file_id, content))
    
    def get_fulltext(self, pdf_file_id: int) -> Optional[str]:
        """获取PDF全文内容"""
        with self.connection() as conn:
            cursor = conn.execute("SELECT content FROM pdf_fulltext WHERE pdf_file_id = ?", (pdf_file_id,))
            row = cursor.fetchone()
            return row[0] if row else None
    
    def search_fulltext(self, keyword: str) -> List[Dict[str, Any]]:
        """全文搜索"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT p.*, f.path as rel_path, f.filename, ft.content,
                       INSTR(LOWER(ft.content), LOWER(?)) as match_pos
                FROM pdf_fulltext ft
                JOIN pdf_files f ON ft.pdf_file_id = f.id
                LEFT JOIN paper_files pf ON f.id = pf.pdf_file_id
                LEFT JOIN papers p ON pf.paper_id = p.id
                WHERE INSTR(LOWER(ft.content), LOWER(?)) > 0
                ORDER BY p.year DESC, p.title
            """, (keyword, keyword))
            return [dict(row) for row in cursor.fetchall()]
    
    def get_unindexed_pdfs(self) -> List[Dict[str, Any]]:
        """获取未建立全文索引的PDF"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT f.* FROM pdf_files f
                LEFT JOIN pdf_fulltext ft ON f.id = ft.pdf_file_id
                WHERE ft.id IS NULL AND f.parse_status IN ('success', 'needs_review')
            """)
            return [dict(row) for row in cursor.fetchall()]
    
    def get_fulltext_stats(self) -> Dict[str, int]:
        """获取全文索引统计"""
        with self.connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM pdf_files WHERE parse_status IN ('success', 'needs_review')").fetchone()[0]
            indexed = conn.execute("""
                SELECT COUNT(*) FROM pdf_fulltext ft JOIN pdf_files f ON f.id = ft.pdf_file_id
                WHERE f.parse_status IN ('success', 'needs_review')
            """).fetchone()[0]
            return {'total': total, 'indexed': indexed}

