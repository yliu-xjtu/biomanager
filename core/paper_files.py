"""查看一篇论文的所有 PDF，添加、替换或解除指定关联。始终保留磁盘原件。"""
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from core.attachments import _file_state, _registered_pdf, _validate_file
from core.paths import attachment_path
from core.scanner import compute_sha256, library_path
from db.maintenance import (
    LibraryFile,
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)


@dataclass(frozen=True)
class PaperFile:
    id: int
    path: str
    size: int
    sha256: str
    parse_status: str
    owners: tuple[int, ...]
    indexed: bool
    file_state: tuple | None

    @property
    def available(self):
        return self.file_state is not None


@dataclass(frozen=True)
class PaperFiles:
    paper_id: int
    title: str
    files: tuple[PaperFile, ...]
    library: LibraryFile
    record_state: tuple


@dataclass(frozen=True)
class BindingPlan:
    snapshot: PaperFiles
    new_path: str
    stored_path: str
    sha256: str
    replace_id: int | None
    reuse_id: int | None
    file_state: tuple


def _saved_state(root, path):
    try:
        saved = attachment_path(root, path)
        if saved and saved.is_file():
            return _file_state(saved)
    except (OSError, ValueError):
        # 即使旧路径有误也要能查看该论文下其余的 PDF。
        pass
    return None


def _snapshot(conn, library, paper_id):
    paper = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
    if not paper:
        raise ValueError("论文已不存在，请刷新列表。")
    rows = conn.execute("""
        SELECT f.id, f.path, f.size, f.sha256, f.parse_status, owner.paper_id,
               EXISTS (SELECT 1 FROM pdf_fulltext WHERE pdf_file_id = f.id) AS indexed
        FROM paper_files pf
        LEFT JOIN pdf_files f ON f.id = pf.pdf_file_id
        JOIN paper_files owner ON owner.pdf_file_id = pf.pdf_file_id
        WHERE pf.paper_id = ? ORDER BY pf.pdf_file_id, owner.paper_id
    """, (paper_id,))
    files = []
    for file_id, group in groupby(rows, key=lambda r: r["id"]):
        if file_id is None:
            raise ValueError("存在无效的附件关联，请先检查数据库。")
        links = list(group)
        first = links[0]
        owners = tuple(r["paper_id"] for r in links)
        files.append(PaperFile(file_id, first["path"], first["size"], first["sha256"],
                               first["parse_status"], owners, bool(first["indexed"]),
                               _saved_state(library.path.parent, first["path"])))
    return PaperFiles(paper_id, paper["title"] or "", tuple(files), library, tuple(paper))


def list_paper_files(db, paper_id: int) -> PaperFiles:
    library = library_file(db)
    with read_snapshot(db) as conn:
        return _snapshot(conn, library, paper_id)


def _check_snapshot(conn, db, snapshot):
    if library_file(db) != snapshot.library:
        raise ValueError("文献库已切换，请重新打开附件列表。")
    if _snapshot(conn, snapshot.library, snapshot.paper_id) != snapshot:
        raise ValueError("论文或附件已变更，请刷新后重新选择。")


def _detach(conn, paper_id, file_id):
    removed = conn.execute("DELETE FROM paper_files WHERE paper_id = ? AND pdf_file_id = ?",
                           (paper_id, file_id))
    if removed.rowcount != 1:
        raise ValueError("原附件关联已变更，已取消操作。")
    # 其他论文仍在使用时保留其正常扫描行为。无主文件保留全文索引，方便手动重新添加。
    conn.execute("""
        INSERT INTO detached_pdfs (pdf_file_id, path, sha256)
        SELECT id, path, sha256 FROM pdf_files
        WHERE id = ? AND NOT EXISTS (SELECT 1 FROM paper_files WHERE pdf_file_id = ?)
        ON CONFLICT(pdf_file_id) DO UPDATE SET path = excluded.path, sha256 = excluded.sha256
    """, (file_id, file_id))


def detach_files(db, snapshot: PaperFiles, file_ids) -> Path:
    """仅解除预览过的关联。写锁内只备份一次，任意一条失败则整批回滚。"""
    ids = tuple(file_ids)
    if not ids or len(set(ids)) != len(ids) or not set(ids).issubset(f.id for f in snapshot.files):
        raise ValueError("请选择本论文已关联的 PDF。")
    with maintenance_transaction(db, extra_tables=("detached_pdfs",)) as conn:
        _check_snapshot(conn, db, snapshot)
        backup = safety_backup(db, "detach")
        _check_snapshot(conn, db, snapshot)
        for file_id in ids:
            _detach(conn, snapshot.paper_id, file_id)
        from db.funding import retire_replaced_evidence
        retire_replaced_evidence(conn, snapshot.paper_id)
    return backup


def _prepare(conn, db, snapshot, path, replace_id):
    _check_snapshot(conn, db, snapshot)
    if replace_id is not None and not any(f.id == replace_id for f in snapshot.files):
        raise ValueError("待替换的附件未与该论文关联。")
    root = snapshot.library.path.parent
    target = root / path
    if not target.is_file():
        raise ValueError("请选择本机已有的 PDF 文件。")
    state = _file_state(target)
    # 先核对路径归属，避免将同一份专利或软著证书当成论文解析。
    try:
        reuse_id = _registered_pdf(conn, root, target)
    except ValueError as exc:
        raise ValueError("此文件已登记为证书或存在多条附件记录，请核对原件。") from exc
    orphan = None
    if reuse_id is not None:
        if conn.execute("SELECT 1 FROM paper_files WHERE pdf_file_id = ?", (reuse_id,)).fetchone():
            raise ValueError("此文件已关联论文，不能重复绑定。")
        orphan = conn.execute("SELECT path, sha256 FROM pdf_files WHERE id = ?", (reuse_id,)).fetchone()
    stored = library_path(str(target), str(root), {orphan["path"]} if orphan else None)
    saved = attachment_path(root, stored)
    if saved is None or not saved.samefile(target):
        raise ValueError("无法确定附件的相对路径，请直接选择原始文件。")
    _validate_file(target, "paper")
    digest = compute_sha256(target)
    if state != _file_state(target):
        raise ValueError("所选文件已变更，请重新选择。")
    # 扫描有时会登记同一论文的多个副本。仅显式恢复先前解除的原件可放行同篇已有的副本。
    restoring = orphan and conn.execute("""
        SELECT 1 FROM detached_pdfs WHERE pdf_file_id = ? AND path = ? AND sha256 = ? COLLATE NOCASE
    """, (reuse_id, stored, digest)).fetchone()
    owner = conn.execute("""
        SELECT pf.paper_id FROM pdf_files f JOIN paper_files pf ON pf.pdf_file_id = f.id
        WHERE f.sha256 = ? COLLATE NOCASE AND pf.paper_id IS NOT ? LIMIT 1
    """, (digest, snapshot.paper_id if restoring else None)).fetchone()
    if owner:
        raise ValueError(f"相同内容的 PDF 已关联论文 #{owner[0]}。若文件已移动，请在文献库检查中重新定位。")
    # 仅允许重新挂接路径与指纹均相同的无主记录，不覆盖原有全文索引。
    if orphan and (orphan["path"] != stored or orphan["sha256"].lower() != digest):
        raise ValueError("此文件与库中已登记的路径或内容不一致，请先核对原件。")
    return BindingPlan(snapshot, str(target), stored, digest, replace_id, reuse_id, state)


def prepare_binding(db, snapshot: PaperFiles, path, *, replace_id=None) -> BindingPlan:
    """只读预览。默认添加；replace_id 必须是当前论文的附件编号。"""
    with read_snapshot(db) as conn:
        return _prepare(conn, db, snapshot, path, replace_id)


def apply_binding(db, plan: BindingPlan) -> Path | None:
    """写锁下重新核对，替换关联前备份。保留其他绑定和原件的全文索引。"""
    from core.funding_check import read_grants
    from db.funding import record_evidence

    snapshot = plan.snapshot
    hits = read_grants(plan.new_path, plan.sha256)
    with maintenance_transaction(db, extra_tables=("detached_pdfs",)) as conn:
        if _prepare(conn, db, snapshot, plan.new_path, plan.replace_id) != plan:
            raise ValueError("所选文件或关联已变更，请重新选择。")
        backup = None
        target = Path(plan.new_path)
        if plan.replace_id is not None:
            backup = safety_backup(db, "binding")
            _check_snapshot(conn, db, snapshot)
            if _file_state(target) != plan.file_state:
                raise ValueError("备份期间所选文件发生变化，已取消替换。")
        pdf_id = plan.reuse_id
        if pdf_id is None:
            info = target.stat()
            pdf_id = conn.execute("""
                INSERT OR ABORT INTO pdf_files (path, filename, sha256, size, mtime, parse_status)
                VALUES (?, ?, ?, ?, ?, 'success')
            """, (plan.stored_path, target.name, plan.sha256, info.st_size, info.st_mtime)).lastrowid
        conn.execute("INSERT OR ABORT INTO paper_files (paper_id, pdf_file_id) VALUES (?, ?)",
                     (snapshot.paper_id, pdf_id))
        if plan.reuse_id is not None:
            conn.execute("DELETE FROM detached_pdfs WHERE pdf_file_id = ?", (pdf_id,))
        if plan.replace_id is not None:
            _detach(conn, snapshot.paper_id, plan.replace_id)
        if hits is not None:
            record_evidence(conn, snapshot.paper_id, "pdf", plan.sha256, hits)
        if _file_state(target) != plan.file_state:
            raise ValueError("保存时所选文件发生变化，已取消操作。")
    return backup
