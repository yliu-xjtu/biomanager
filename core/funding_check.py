"""本机 PDF 核对。先读原件，写入时重查库、附件归属和内容指纹。"""
import logging

from core.funding_extract import extract_funding
from core.paths import attachment_path
from core.scanner import compute_sha256
from db.funding import record_evidence
from db.maintenance import library_file, read_snapshot

logger = logging.getLogger(__name__)


def read_grants(path, digest):
    """文字层缺失和已读但未找到编号有不同含义。解析失败不能阻止导入论文。"""
    try:
        hits = extract_funding(str(path))
        if compute_sha256(path) == digest:
            return hits
    except (OSError, RuntimeError, ValueError, TypeError):
        logger.debug("无法核对 PDF 资助号", exc_info=True)
    return None


def unchecked_files(db, records):
    """多份 PDF 先查最后添加的附件。同一论文相同内容的副本只查一次。"""
    wanted = {r.id for r in records if r.kind == "paper"}
    files = {}
    with read_snapshot(db) as conn:
        for pid, path, digest in conn.execute("""
            SELECT pf.paper_id, f.path, f.sha256 FROM paper_files pf
            JOIN pdf_files f ON f.id=pf.pdf_file_id
            WHERE f.parse_status NOT IN ('pending','failed') AND COALESCE(f.parse_error,'')=''
            AND NOT EXISTS (SELECT 1 FROM funding_evidence e WHERE e.paper_id=pf.paper_id
                            AND e.source='pdf' AND e.fingerprint=f.sha256)
            ORDER BY f.id DESC"""):
            if pid in wanted:
                files.setdefault((pid, digest), []).append(path)
    return files


def check_file(db, library, pid, digest, paths):
    for raw in paths:
        path = attachment_path(library.path.parent, raw)
        if not path or not path.is_file():
            continue
        hits = read_grants(path, digest)
        if hits is None:
            continue
        with db.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if library_file(db) != library or not conn.execute("""
                SELECT 1 FROM paper_files pf JOIN pdf_files f ON f.id=pf.pdf_file_id
                WHERE pf.paper_id=? AND f.path=? AND f.sha256=?
                AND f.parse_status NOT IN ('pending','failed') AND COALESCE(f.parse_error,'')=''
            """, (pid, raw, digest)).fetchone():
                return False
            record_evidence(conn, pid, "pdf", digest, hits)
        return True
    return False
