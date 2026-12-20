"""论文列表、筛选和编辑共用的类型。保留旧库未确认的 article 占位。"""

ENTRY_LABELS = {
    "": "待确认",
    "article": "期刊论文",
    "inproceedings": "会议论文",
    "proceedings": "会议录",
    "book": "专著",
    "inbook": "专著章节",
    "incollection": "文集章节",
    "phdthesis": "博士论文",
    "mastersthesis": "硕士论文",
    "techreport": "技术报告",
    "unpublished": "未发表",
    "patent": "专利",
    "misc": "其他",
}


def paper_entry(paper):
    entry = str(paper.get("entry_type") or "article").lower()
    kind = paper.get("publication_type")
    if entry == "conference" or (entry == "article" and kind == "conference"):
        return "inproceedings"
    if entry == "article" and kind != "journal":
        return "book" if kind == "book" else ""
    return entry if entry in ENTRY_LABELS else "misc"


def publication_type(entry):
    if entry == "article":
        return "journal"
    if entry in ("inproceedings", "proceedings", "conference"):
        return "conference"
    if entry in ("book", "inbook", "incollection"):
        return "book"
    return "other"


def impact_tooltip(paper):
    if publication_type(paper_entry(paper)) == "conference":
        return "会议论文不适用期刊影响因子。"
    if paper.get("impact_factor") is None:
        return "尚无影响因子。可在「工具 → 更新影响因子」按期刊匹配。"
    year = paper.get("impact_factor_year")
    source = paper.get("impact_factor_source") or "手动填写或旧库记录"
    return (f"影响因子 {paper['impact_factor']} · {str(year) + ' 年' if year else '年度待核实'}"
            f"\n来源  {source}")
