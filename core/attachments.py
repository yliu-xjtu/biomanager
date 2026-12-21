"""查找失效附件，预览并确认重定位。只更新文献库，不移动或复制附件。"""
import errno
import os
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.i18n import tr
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
class MissingAttachment:
    kind: str
    record_id: int
    title: str
    path: str
    file_id: int | None
    sha256: str | None
    reason: str
    library: LibraryFile


@dataclass(frozen=True)
class RelinkPlan:
    item: MissingAttachment
    new_path: str
    match: bool | None
    affected_ids: tuple[int, ...]
    stored_path: str
    sha256: str
    record_state: tuple
    file_state: tuple
    merge_file_id: int | None = None

    @property
    def affected_count(self):
        return len(self.affected_ids)


_CERTIFICATES = {"patent": "patents", "software": "softwares"}
_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def _missing_reason(root, path):
    try:
        target = attachment_path(root, path)
        if target is None:
            return tr("其他系统的绝对路径，请重新定位附件", "Path from another system. Relink this attachment.")
        if target.is_file():
            return None
        return tr("路径不是文件", "Path is not a file") if target.exists() else tr("文件不存在", "Missing file")
    except (OSError, ValueError):
        return tr("无法访问原路径", "Path inaccessible")


def find_missing(db, *, cancelled=lambda: False) -> list[MissingAttachment]:
    library = library_file(db)
    missing = []
    # 列表页只展示第一份可用附件，此处须检查全部绑定关系。
    with read_snapshot(db) as conn:
        for kind, record_id, title, path, file_id, digest in conn.execute("""
            SELECT 'paper', p.id, p.title, f.path, f.id, f.sha256
            FROM papers p JOIN paper_files pf ON pf.paper_id = p.id
            JOIN pdf_files f ON f.id = pf.pdf_file_id
            UNION ALL SELECT 'patent', id, title, file_path, NULL, NULL FROM patents
            UNION ALL SELECT 'software', id, COALESCE(NULLIF(software_name, ''), title),
                             file_path, NULL, NULL FROM softwares
            ORDER BY 1, 2, 5
        """):
            if cancelled():
                return []
            if not path or not path.strip():
                continue
            reason = _missing_reason(library.path.parent, path)
            if reason:
                missing.append(MissingAttachment(kind, record_id, title or "", path,
                                                 file_id, digest or None, reason, library))
    return missing


def _records(conn, item):
    """保存受影响条目和 PDF 记录的快照，确认时连同共享关系一起比较。"""
    changed = ValueError(tr("原条目或附件关联已变更，请重新检查。", "The record or attachment link changed. Check again."))
    if item.kind == "paper":
        pdf = conn.execute("SELECT * FROM pdf_files WHERE id = ?", (item.file_id,)).fetchone()
        if not pdf or (pdf["path"], pdf["sha256"] or None) != (item.path, item.sha256):
            raise changed
        rows = conn.execute("""
            SELECT p.* FROM paper_files pf LEFT JOIN papers p ON p.id = pf.paper_id
            WHERE pf.pdf_file_id = ? ORDER BY p.id
        """, (item.file_id,)).fetchall()
        if not any(r["id"] == item.record_id and (r["title"] or "") == item.title for r in rows):
            raise changed
        if any(r["id"] is None for r in rows):
            raise ValueError(tr("该附件存在无效的论文关联，请先处理失效关联。", "Repair the broken paper link for this attachment first."))
        return (tuple(pdf), *map(tuple, rows)), tuple(r["id"] for r in rows)
    if item.kind not in _CERTIFICATES or item.file_id is not None or item.sha256 is not None:
        raise changed
    table = _CERTIFICATES[item.kind]
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (item.record_id,)).fetchone()
    if not row or row["file_path"] != item.path:
        raise changed
    title = row["software_name"] if item.kind == "software" else None
    if (title or row["title"] or "") != item.title:
        raise changed
    return tuple(row), (item.record_id,)


def _file_state(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _validate_file(target, kind):
    suffix = target.suffix.lower()
    if suffix != ".pdf" and (kind == "paper" or suffix not in _IMAGE_TYPES):
        raise ValueError(
            tr(
                "论文须选择 PDF，证书须选择 PDF 或受支持的图片。",
                "Choose a PDF for a paper, or a PDF or supported image for a certificate.",
            )
        )
    try:
        if suffix == ".pdf":
            with fitz.open(str(target)) as doc:
                if not doc.is_pdf or doc.page_count < 1:
                    raise ValueError()
        else:
            fitz.Pixmap(str(target))  # 校验图片可解码，不能只看扩展名。
    except Exception as exc:
        raise ValueError(
            tr(
                "无法读取所选的 PDF 或证书图片，请检查文件格式。",
                "Cannot read the selected PDF or certificate image. Check its format.",
            )
        ) from exc


def _registered_files(conn, root, *, cancelled=lambda: False):
    """逐一解析已登记路径，供单项检查或建立批量操作的文件索引。"""
    for file_id, path in conn.execute("""
        SELECT id, path FROM pdf_files
        UNION ALL SELECT NULL, file_path FROM patents
        UNION ALL SELECT NULL, file_path FROM softwares
        UNION ALL SELECT NULL, path FROM patent_files
        UNION ALL SELECT NULL, path FROM software_files
    """):
        if cancelled():
            raise InterruptedError(tr("已停止检查附件。", "Attachment check stopped."))
        if not path or "\x00" in path:
            continue
        try:
            saved = attachment_path(root, path)
            if saved is None:
                continue
            candidate = saved.stat()
        except OSError as exc:
            # 旧库中的无效路径不可能与目标文件相同。权限等其他错误仍需停止操作。
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                continue
            # Windows 对过长的文件名可能返回 ERROR_INVALID_NAME 或 ERROR_FILENAME_EXCED_RANGE。
            if getattr(exc, "winerror", None) in (123, 206):
                continue
            raise
        yield file_id, path, candidate


def _registered_pdf(conn, root, target):
    """检查所有类别的路径占用，包括相对路径、符号链接和硬链接。"""
    found = None
    target_stat = target.stat()
    for file_id, path, candidate in _registered_files(conn, root):
        if os.path.samestat(candidate, target_stat):
            if file_id is None or found is not None:
                raise ValueError(
                    tr(
                        f"所选文件已在库中登记，不能覆盖已有绑定：{path}",
                        f"This file is already linked. Choose a different file.\n{path}",
                    )
                )
            found = file_id
    return found


def _merge_candidate(conn, item, new_id, match, count):
    # 改名后先按 F5 的情况。仅允许同一篇论文独占、内容一致的两份附件合并。
    row = conn.execute("SELECT * FROM pdf_files WHERE id = ?", (new_id,)).fetchone()
    owners = [r[0] for r in conn.execute("SELECT paper_id FROM paper_files WHERE pdf_file_id = ?", (new_id,))]
    if count != 1 or owners != [item.record_id] or not match or row["sha256"].lower() != item.sha256.lower():
        raise ValueError(
            tr(
                "所选 PDF 已在库中登记，不能覆盖已有绑定或合并不同内容的附件。",
                "This PDF is already linked. Existing links cannot be overwritten or merged with different files.",
            )
        )
    if conn.execute("""
        SELECT 1 FROM pdf_fulltext a, pdf_fulltext b
        WHERE a.pdf_file_id = ? AND b.pdf_file_id = ? AND a.content IS NOT b.content
    """, (item.file_id, new_id)).fetchone():
        raise ValueError(
            tr(
                "两个附件的全文索引内容不同，无法自动合并。",
                "These attachments have different full-text indexes and cannot be merged automatically.",
            )
        )
    return tuple(row)


def _prepare(conn, db, item, new_path, *, occupied=None, verified=None):
    library = library_file(db)
    root = library.path.parent
    if item.library != library:
        raise ValueError(tr("文献库已切换，请重新检查。", "The library changed. Check again."))
    records, ids = _records(conn, item)
    if not _missing_reason(root, item.path):
        raise ValueError(tr("原附件已恢复，无需重新定位。", "The original attachment is available again. No relink needed."))
    target = attachment_path(root, new_path)
    if target is None:
        raise ValueError(tr("请选择本机上的文件。", "Choose a local file."))
    target = target.absolute()
    if not target.is_file():
        raise ValueError(tr("所选文件不存在或不是普通文件。", "Choose an existing regular file."))
    state = _file_state(target)
    _validate_file(target, item.kind)
    # 批量查找只接受尚未占用的目标，文件指纹只在扫描时的文件状态未变时复用。
    if occupied is not None and state[:2] in occupied:
        raise ValueError(tr("目标已在库中登记，请单独核对。", "This file is already linked. Review it individually."))
    merge_id = _registered_pdf(conn, root, target) if occupied is None else None
    if verified is not None and verified[0] != state:
        raise ValueError(tr("扫描后文件已变更，请重新查找。", "The file changed after scanning. Search again."))
    digest = compute_sha256(target) if verified is None else verified[1]
    if state != _file_state(target):
        raise ValueError(tr("所选文件已变更，请重新选择。", "The selected file changed. Choose again."))
    match = digest == item.sha256.lower() if item.sha256 else None
    if len(ids) > 1 and not match:
        raise ValueError(
            tr(
                "多篇论文共享该附件，只能选择与原文件指纹相同的 PDF。",
                "This attachment is shared by several papers. Choose a PDF with the same fingerprint.",
            )
        )
    if merge_id is not None:
        records += (_merge_candidate(conn, item, merge_id, match, len(ids)),)
    stored_path = library_path(str(target), str(root))
    if not (root / stored_path).samefile(target):
        raise ValueError(tr("无法确定附件的相对路径，请直接选择原始文件。", "Cannot resolve the relative path. Choose the original file directly."))
    return RelinkPlan(item, str(target), match, ids, stored_path,
                      digest, records, state, merge_id)


def prepare_relink(db, item: MissingAttachment, new_path) -> RelinkPlan:
    with read_snapshot(db) as conn:
        return _prepare(conn, db, item, new_path)


def _update_pdf_path(conn, plan):
    target = Path(plan.new_path)
    info = target.stat()
    conn.execute("""
        UPDATE OR ABORT pdf_files SET path = ?, filename = ?, sha256 = ?, size = ?, mtime = ?,
                             last_scanned_at = strftime('%s', 'now')
        WHERE id = ?
    """, (plan.stored_path, target.name, plan.sha256, info.st_size, info.st_mtime, plan.item.file_id))


def apply_relink(db, plan: RelinkPlan) -> Path:
    from core.funding_check import read_grants
    from db.funding import record_evidence

    item = plan.item
    hits = read_grants(plan.new_path, plan.sha256) if item.kind == "paper" and not plan.match else None
    with maintenance_transaction(db) as conn:
        if _prepare(conn, db, item, plan.new_path) != plan:
            raise ValueError(tr("条目、关联关系或所选文件已变更，请重新检查。", "The record, link or selected file changed. Check again."))
        backup = safety_backup(db, "relink")
        target = Path(plan.new_path)
        if not _missing_reason(item.library.path.parent, item.path) or _file_state(target) != plan.file_state:
            raise ValueError(tr("备份期间附件发生变化，已停止重新定位。", "An attachment changed during backup. Relinking stopped."))
        if plan.merge_file_id is not None:
            # 若新路径尚无全文索引则迁移旧索引；已有相同内容时只保留新路径版本。
            conn.execute("""
                UPDATE OR ABORT pdf_fulltext SET pdf_file_id = ? WHERE pdf_file_id = ?
                AND NOT EXISTS (SELECT 1 FROM pdf_fulltext WHERE pdf_file_id = ?)
            """, (plan.merge_file_id, item.file_id, plan.merge_file_id))
            # 早期库不一定有级联删除约束。
            conn.execute("DELETE FROM pdf_fulltext WHERE pdf_file_id = ?", (item.file_id,))
            conn.execute("DELETE FROM paper_files WHERE pdf_file_id = ?", (item.file_id,))
            conn.execute("DELETE FROM pdf_files WHERE id = ?", (item.file_id,))
        elif item.kind == "paper":
            _update_pdf_path(conn, plan)
            if not plan.match:
                if hits is not None:
                    for pid in plan.affected_ids:
                        record_evidence(conn, pid, "pdf", plan.sha256, hits, trusted=False)
                conn.execute("DELETE FROM pdf_fulltext WHERE pdf_file_id = ?", (item.file_id,))
                conn.execute("""
                    UPDATE OR ABORT pdf_files SET parse_status = 'needs_review', parse_error = NULL WHERE id = ?
                """, (item.file_id,))
        else:
            table = _CERTIFICATES[item.kind]
            conn.execute(f"UPDATE OR ABORT {table} SET file_path = ?, updated_at = strftime('%s', 'now') WHERE id = ?",
                         (plan.stored_path, item.record_id))
    return backup
