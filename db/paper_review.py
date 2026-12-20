"""仅记住用户已核实的题录快照，不改论文、附件或解析结果。"""
import hashlib
import json
from itertools import groupby
from operator import itemgetter

from core.doi import valid_doi
from core.names import author_key, byline
from db.maintenance import maintenance_transaction, read_snapshot


def _fingerprint(paper, hashes):
    # 星标、标签、摘记、排序及文件改名不影响核实结果。附件内容以库中登记的哈希为准。
    values = [paper.get(key) for key in ("id", "created_at", "title", "year", "venue",
                                         "publication_type", "entry_type")]
    values.append(valid_doi(paper.get("doi")) or paper.get("doi"))
    values.append([author_key(name) or name for name in byline(paper)])
    values.append(sorted(hashes))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def reviewed_ids(db, papers):
    """按整库快照一次读取已核实条目，筛选和切换排序时不再访问附件。"""
    reviewed = set()
    records = {row["id"]: row for row in papers}
    with read_snapshot(db) as conn:
        cursor = conn.execute("""
            SELECT c.paper_id, c.fingerprint, f.sha256
            FROM paper_review_confirmations c
            LEFT JOIN paper_files pf ON pf.paper_id = c.paper_id
            LEFT JOIN pdf_files f ON f.id = pf.pdf_file_id
            ORDER BY c.paper_id
        """)
        for pid, rows in groupby(cursor, itemgetter(0)):
            if pid in records:
                batch = list(rows)
                hashes = [r[2] for r in batch if r[2] is not None]
                if batch[0][1] == _fingerprint(records[pid], hashes):
                    reviewed.add(pid)
    return reviewed


def set_reviewed(db, paper, reviewed):
    """核实和恢复即时生效。检查呈现的论文及关联，禁止对过期预览作决定。"""
    pid = paper["id"]
    with maintenance_transaction(db, extra_tables=("paper_review_confirmations",)) as conn:
        row = conn.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone()
        hashes = [r[0] for r in conn.execute("""
            SELECT f.sha256 FROM paper_files pf JOIN pdf_files f ON f.id = pf.pdf_file_id
            WHERE pf.paper_id = ?
        """, (pid,))]
        if (row is None or not dict(row).items() <= paper.items()
                or len(hashes) != paper["file_count"] or (hashes and paper["sha256"] not in hashes)):
            raise ValueError("论文或附件已变更，请刷新后重试。")
        signature = _fingerprint(paper, hashes)
        if reviewed:
            conn.execute("""
                INSERT INTO paper_review_confirmations (paper_id, fingerprint) VALUES (?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET fingerprint=excluded.fingerprint
            """, (pid, signature))
        else:
            result = conn.execute("DELETE FROM paper_review_confirmations WHERE paper_id=? AND fingerprint=?",
                                  (pid, signature))
            if not result.rowcount:
                raise ValueError("核实记录已变更，请刷新后重试。")
