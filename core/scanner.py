import hashlib
import logging
import os
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Optional, Tuple

from core.paths import RegisteredPaths, attachment_path, path_key
from core.settings import read_preferences

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def get_excluded_folders() -> List[str]:
    """从配置文件读取排除的文件夹列表"""
    folders = read_preferences().get('excluded_folders', [])
    return [f for f in folders if isinstance(f, str)] if isinstance(folders, list) else []


def is_path_excluded(path: str, root_dir: str, excluded_folders: List[str]) -> bool:
    """检查路径是否在排除列表中"""
    if not excluded_folders:
        return False
    
    # 获取相对于根目录的路径
    try:
        rel_path = os.path.relpath(path, root_dir)
        # 统一使用正斜杠
        rel_path = path_key(rel_path)
        
        for excluded in excluded_folders:
            excluded = path_key(excluded)
            # 检查路径是否以排除文件夹开头
            if rel_path == excluded or rel_path.startswith(excluded + '/'):
                return True
    except ValueError:
        # 在不同驱动器上时relpath会抛出异常
        pass
    
    return False


def compute_sha256(file_path: str | Path) -> str:
    sha256_hash = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256_hash.update(chunk)
        return sha256_hash.hexdigest()
    except Exception as e:
        logger.error(f"Failed to compute hash for {file_path}: {e}")
        raise

def scan_directory(root_dir: str, extensions: tuple = ('.pdf', '.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff'), excluded_folders: List[str] = None) -> List[str]:
    """
    扫描目录中的文件
    
    Args:
        root_dir: 根目录路径
        extensions: 要扫描的文件扩展名
        excluded_folders: 要排除的文件夹列表（相对于root_dir的路径）
                         如果为None，则从配置文件读取
    
    Returns:
        找到的文件路径列表
    """
    files = []
    
    # 如果没有传入排除列表，从配置文件读取
    if excluded_folders is None:
        excluded_folders = get_excluded_folders()
    
    # 记录排除的文件夹
    if excluded_folders:
        logger.info(f"Excluded folders: {excluded_folders}")
    
    try:
        for dirpath, dirnames, filenames in os.walk(root_dir):
            # 检查当前目录是否应该被排除
            if is_path_excluded(dirpath, root_dir, excluded_folders):
                # 清空dirnames以阻止os.walk进入子目录
                dirnames.clear()
                logger.debug(f"Skipping excluded directory: {dirpath}")
                continue
            
            # 从dirnames中移除排除的子目录，防止os.walk进入
            dirs_to_remove = []
            for dirname in dirnames:
                subdir_path = os.path.join(dirpath, dirname)
                if is_path_excluded(subdir_path, root_dir, excluded_folders):
                    dirs_to_remove.append(dirname)
            for dirname in dirs_to_remove:
                dirnames.remove(dirname)
                logger.debug(f"Skipping excluded subdirectory: {dirname}")
            
            for filename in filenames:
                if filename.lower().endswith(extensions):
                    full_path = os.path.join(dirpath, filename)
                    files.append(full_path)
        
        logger.info(f"Found {len(files)} files in {root_dir}")
    except Exception as e:
        logger.error(f"Error scanning directory {root_dir}: {e}")
    return files

def get_file_info(file_path: str) -> Dict[str, any]:
    try:
        stat = os.stat(file_path)
        filename = os.path.basename(file_path)
        return {
            'path': file_path,
            'filename': filename,
            'size': stat.st_size,
            'mtime': stat.st_mtime,
            'sha256': compute_sha256(file_path)
        }
    except Exception as e:
        logger.error(f"Failed to get file info for {file_path}: {e}")
        return {
            'path': file_path,
            'filename': os.path.basename(file_path) if file_path else '',
            'size': 0,
            'mtime': 0,
            'sha256': '',
            'error': str(e)
        }

def compare_file_changes(existing_info: Dict, new_info: Dict) -> bool:
    return (existing_info.get('sha256') != new_info.get('sha256') or
            existing_info.get('size') != new_info.get('size') or
            existing_info.get('mtime') != new_info.get('mtime'))


def registered_paths(db) -> RegisteredPaths:
    """每批扫描只读一次原始路径，避免对每个文件遍历三张表。"""
    with db.connection() as conn:
        return RegisteredPaths(path for (path,) in conn.execute("""
            SELECT path FROM pdf_files
            UNION ALL SELECT file_path FROM patents
            UNION ALL SELECT file_path FROM softwares
        """) if path)


def library_path(path: str, root_dir: str, registered: set[str] | None = None) -> str:
    """保留旧库已有的路径写法。Windows 跨盘时使用绝对路径。"""
    try:
        relative = os.path.relpath(path, root_dir)
    except ValueError:
        return os.path.abspath(path)
    if relative.startswith(os.pardir + os.sep):
        # 文件选择器可能返回库目录符号链接解析后的真实路径。
        source, real_root = Path(path).absolute(), Path(root_dir).resolve()
        if source.is_relative_to(real_root):
            relative = str(source.relative_to(real_root))
    if os.name != "nt" and PureWindowsPath(relative).is_absolute():
        # POSIX 中合法的本地文件名，须与 Windows 旧库的绝对路径区分。
        relative = "./" + relative
    if registered:
        if not isinstance(registered, RegisteredPaths):
            registered = RegisteredPaths(registered)
        return registered.match(root_dir, relative)
    return relative


def copy_dropped_pdf(path: str, root_dir: str, db=None, *, reuse_paper=True, registered=None,
                     before_copy=None) -> Optional[str]:
    """库内文件直接使用。外部同名文件复用相同内容的副本，避免覆盖其他文件。"""
    import shutil
    from itertools import count

    source = Path(path).resolve(strict=True)
    # 仅用真实路径判断边界。返回路径仍以数据库目录为基准，例如 macOS 的 /var 和 /private/var。
    root = Path(root_dir).absolute()
    real_root = root.resolve()
    if source.is_relative_to(real_root):
        return str(root / source.relative_to(real_root))

    digest = None
    if db is not None and reuse_paper:
        digest = compute_sha256(source)
        duplicate = db.get_paper_by_pdf_sha256(digest)
        if duplicate:
            # 旧附件可能已移动或替换，复用之前先检查库内的实际文件。
            saved = attachment_path(root, duplicate["file_path"])
            if saved and saved.resolve().is_relative_to(real_root) and saved.is_file() and compute_sha256(saved) == digest:
                return str(saved)

    checked_digest = None
    for counter in count():
        target = root / (source.name if counter == 0 else f"{source.stem}_{counter}{source.suffix}")
        if db is not None and not target.exists():
            # 失效证书没有指纹可供核对，必须留给用户手动重定位。
            if registered is None:
                registered = registered_paths(db)
            name = library_path(target, root, registered)
            if db.has_certificate(name):
                continue
            reserved = db.get_pdf_by_path(name)
            if reserved and (not reuse_paper or reserved["sha256"] != digest) and db.get_paper_by_pdf_path(name):
                continue
        # 外部专利仅在需要新副本时预读。目标已存在时仍走原有的路径复用逻辑。
        if before_copy and checked_digest is None and not target.exists():
            checked_digest = digest = compute_sha256(source)
            if not before_copy(str(source)):
                return None
            if compute_sha256(source) != checked_digest:
                raise ValueError("证书在识别期间已变更，请重新导入。")
        try:
            output = target.open("xb")
        except FileExistsError:
            if not target.is_symlink() and target.is_file() and target.stat().st_size == source.stat().st_size:
                digest = digest or compute_sha256(source)
                if compute_sha256(target) == digest:
                    return str(target)
            continue
        try:
            with output, source.open("rb") as stream:
                shutil.copyfileobj(stream, output)
        except OSError:
            target.unlink(missing_ok=True)
            raise
        if checked_digest and compute_sha256(target) != checked_digest:
            raise ValueError("副本与识别的证书不一致，未写入数据库，请检查文件。")
        return str(target)


def _candidate_conflicts(local: Dict, doi: str | None, candidate: Dict, lookup) -> bool:
    """比较 PDF、解析结果和库中记录，任何明确冲突都不能被高分抵消。"""
    from core.doi import valid_doi
    from core.resolver import titles_conflict

    if titles_conflict(local["title"], candidate.get("title")):
        return True
    if not doi:
        return False
    for raw in (local["doi"], candidate.get("doi")):
        if raw and (valid_doi(raw) or "").lower() != doi.lower():
            return True
    stored = lookup(doi) if lookup else None
    return bool(stored and any(titles_conflict(title, stored["title"])
                               for title in (local["title"], candidate.get("title"))))


def _paper_metadata(meta: Dict, filename: str, lookup=None, *, services=None) -> Tuple[Dict, str]:
    """只自动采纳能和本地题录、已有论文相互印证的结果。"""
    from config import DOI_MATCH_THRESHOLD
    from core.doi import valid_doi
    from core.extractor import generate_bibtex_key, needs_ocr
    from core.names import normalize_authors, normalize_venue
    from core.resolver import detect_publication_type, resolve_doi, titles_conflict

    fields = {key: meta.get(key) for key in (
        "title", "authors", "year", "venue", "doi", "url", "volume", "issue", "pages",
    )}
    local_doi = fields["doi"] = valid_doi(fields["doi"])
    existing = lookup(local_doi) if local_doi and lookup else None
    uncertain = meta.get("doi_uncertain") or (meta.get("doi") and not local_doi)
    resolved = None
    conflict = False
    if meta.get("local_ocr"):
        # 扫描件中数字、字母容易混淆。OCR 的 DOI 仅作手动核对候选，不作自动归并键。
        fields.update(doi=None, source="review")
        status = "needs_review"
    elif uncertain or (existing and titles_conflict(fields["title"], existing["title"])):
        fields.update(doi=None, source="review")
        status = "needs_review"
    elif meta.get("layout") and all(fields[key] for key in ("title", "authors", "venue", "year")):
        # 版面可靠的题录无需外部查询，尤其要避免中文原题名被英文译名覆盖。
        review = meta.get("filename_hints") or meta.get("ocr_fields") or not local_doi
        fields["source"] = "review" if review else "pdf"
        status = "needs_review" if review else "success"
    elif needs_ocr(meta.get("text", "")):
        status = "needs_ocr"
    elif existing:
        status = "success"
    else:
        resolved = {}
        try:
            doi, confidence, source, candidate = resolve_doi(fields.copy())
        except Exception as exc:
            logger.warning("Failed to resolve DOI for %s: %s", filename, exc)
            doi, confidence, source, candidate = None, 0, "none", {}

        doi = valid_doi(doi)
        candidate = candidate or {}
        conflict = _candidate_conflicts(fields, doi, candidate, lookup)
        if (doi and not conflict and confidence >= DOI_MATCH_THRESHOLD
                and source in ("auto", "doi_lookup")):
            fields["doi"] = doi
            resolved = candidate
            for key in ("title", "authors", "year", "venue", "url", "volume", "issue", "pages"):
                if services and key == "authors" and fields[key] and candidate.get(key):
                    # 旧流程的索引结果也要保留本地署名的顺序，不以缩写或其他人覆盖。
                    from core.smart_review import _names
                    before, after = _names(fields[key]), _names(candidate[key])
                    if before and after[:len(before)] != before:
                        if before[:len(after)] != after:
                            services.problem("公开题录与原件的作者顺序或姓名不一致")
                            services.offer(key, candidate[key])
                        continue
                if candidate.get(key):
                    fields[key] = candidate[key]
            status = "success"
        else:
            # 网络不可用时保留首页明确给出的 DOI。冲突或歧义时清除关联键，
            # 否则 save_import 会将新 PDF 挂给已有论文。
            if conflict or source == "review":
                fields["doi"] = None
                source = "review"
                if confidence >= DOI_MATCH_THRESHOLD:
                    confidence = 0
            status = "needs_review"
        fields["source"] = source
        fields["confidence"] = confidence

    if services and not existing and not (lookup and fields["doi"] and lookup(fields["doi"])):
        from core.import_paper import improve_paper
        from core.smart_review import issues

        if uncertain or conflict:
            services.problem("题名或 DOI 有冲突，未自动关联")
        else:
            services.set_index(meta, resolved)
            services.changes = improve_paper(meta, fields.copy(), services)
            fields.update(services.changes)
        services.issues = issues(fields)
        if services.solo_verified:
            services.issues.pop("authors", None)
        if services.reasons or services.issues:
            if status != "needs_ocr":
                status = "needs_review"
        elif services.changes or services.solo_verified:
            status = "success"
    elif services and existing and not fields["doi"]:
        services.problem("同一 DOI 对应不同题名，请核对 PDF 关联")

    fields["title"] = fields["title"] or filename
    fields["authors"] = normalize_authors(fields["authors"] or "") or None
    fields["venue"] = normalize_venue(fields["venue"] or "") or None
    fields["publication_type"] = detect_publication_type(fields["venue"])
    if (fields["publication_type"] == "other" and meta.get("layout") == "zh" and fields["venue"]
            and (fields["issue"] or "专刊" in (meta.get("text") or "")[:100])):
        fields["publication_type"] = "journal"
    if fields["publication_type"] == "conference":
        fields["entry_type"] = "inproceedings"
    fields["bibtex_key"] = generate_bibtex_key(fields)
    return fields, status


def import_paper(db, path: str, rel_path: str, *, session=None) -> Optional[int]:
    """扫描和拖入共用。返回新增/更新的论文 ID，内容未变化则返回 None。"""
    from core.doi import valid_doi
    from core.extractor import extract_metadata_from_pdf, needs_ocr
    from core.funding_check import read_grants
    from core.import_services import ChangedFile, DetectedCertificate, Services, check_paper_page
    from core.resolver import titles_conflict

    info = get_file_info(path)
    if info.get("error"):
        raise OSError(info["error"])

    existing = db.get_pdf_by_path(rel_path)
    linked = db.get_paper_by_pdf_path(rel_path) if existing else None
    # 必须在按指纹复用其他副本之前跳过，避免重新挂接已解除的副本。
    if existing and not linked and db.is_detached_pdf(existing["id"], rel_path, info["sha256"]):
        return None
    if (linked and existing["sha256"] == info["sha256"]
            and existing["parse_status"] not in ("failed", "pending")):
        return None

    info["path"] = rel_path
    try:
        # 同一份 PDF 的副本沿用已有条目，仍记录各自的附件路径。
        if not linked:
            duplicate = db.get_paper_by_pdf_sha256(info["sha256"])
            if duplicate:
                info["parse_status"] = duplicate["parse_status"]
                return db.save_import(info, paper_id=duplicate["id"])

        meta = extract_metadata_from_pdf(path)
        if meta.get("error"):
            raise ValueError(meta["error"])

        # 同一路径内容发生变化时只刷新附件信息，保留已有编目和人工修改。
        if linked:
            doi = valid_doi(meta.get("doi"))
            previous = valid_doi(linked.get("doi"))
            if (titles_conflict(meta.get("title"), linked.get("title"))
                    or (doi and previous and doi.casefold() != previous.casefold())):
                # 保留真实文件指纹供索引和人工核对，但不能把这篇论文当作副本归属。
                info["parse_error"] = "附件内容与原题录冲突，请核对论文与 PDF 的关联。"
                status = "needs_review"
            elif meta.get("local_ocr") or meta.get("doi_uncertain"):
                status = "needs_review"
            elif needs_ocr(meta.get("text", "")):
                status = "needs_ocr"
            elif doi and previous and doi.lower() == previous.lower():
                status = "success"
            else:
                status = "needs_review"
            info["parse_status"] = status
            hits = None if info.get("parse_error") else read_grants(path, info["sha256"])
            return db.save_import(info, paper_id=linked["id"], funding_hits=hits,
                                  trusted_funding=status == "success")

        services = Services(session, "paper", path, info["sha256"]) if session and session.options.enabled else None
        if session:
            # 即使名为 scan.pdf，也不得把证书全文发给论文检索服务或大模型。
            check_paper_page(meta.get("text"), info["sha256"])
        fields, info["parse_status"] = _paper_metadata(meta, info["filename"], db.get_paper_by_doi,
                                                       services=services)
        hits = read_grants(path, info["sha256"])
        if services:
            services.check(db)
        created = {} if services else None
        pid = db.save_import(info, fields=fields, created=created, funding_hits=hits)
    except (ChangedFile, DetectedCertificate):
        raise
    except Exception as exc:
        info.update(parse_status="failed", parse_error=str(exc)[:500])
        db.upsert_pdf_file(**info)
        raise
    if services and created:
        services.finish(created, rel_path, services.changes, services.issues)
    return pid
