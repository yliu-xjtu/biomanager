"""Keep display language separate from document contents and persistent preference keys."""
from core.settings import read_preferences


def _initial_language():
    return "en" if read_preferences().get("language") == "en" else "zh"


_language = None


def language():
    global _language
    if _language is None:
        _language = _initial_language()
    return _language


def set_language(locale):
    """Set at startup, before constructing UI elements. Tests can also use this in isolation."""
    global _language
    if locale not in ("zh", "en"):
        raise ValueError(locale)
    _language = locale


def tr(zh, en):
    """Only translate UI strings. No network calls, no rewriting of user content."""
    return en if language() == "en" else zh


# Shared, fixed field names from the data layer. Never apply this to arbitrary record values.
_LABELS = {
    "条目类型": "Entry type", "出版类型": "Publication type", "摘要": "Abstract", "DOI 相同": "Same DOI",
    "关联同一 PDF": "Same PDF", "PDF 指纹相同": "Same PDF fingerprint",
    "标题和年份相同": "Same title and year", "标题和第一作者相同": "Same title and first author",
    "待核对": "Needs review", "已核实": "Verified", "类型待确认": "Unknown type", "第一作者": "First author",
    "缺作者": "Missing authors", "缺 DOI": "Missing DOI", "多份附件": "Multiple files", "缺发明人": "Missing inventors",
    "缺专利号": "Missing patent no.", "缺登记号": "Missing reg. no.", "缺著作权人": "Missing owner",
    "已星标": "Starred", "未标标签": "Untagged", "未关联附件": "No attachment", "年份未填": "Missing year",
    "序号": "No.", "标题": "Title", "作者": "Authors", "年份": "Year", "期刊或会议": "Journal or conference",
    "文件名": "File", "附件解析": "File status", "匹配分": "Score", "引用键": "Citation key", "标签": "Tags",
    "本人位次": "My position", "通讯作者": "Corresponding author", "类型": "Type", "影响因子": "Impact factor",
    "卷": "Volume", "期": "Issue", "页码": "Pages", "链接": "URL", "BibTeX 键": "BibTeX key",
    "待确认": "Unconfirmed", "期刊论文": "Journal article", "会议论文": "Conference paper",
    "会议录": "Proceedings", "专著": "Book", "专著章节": "Book chapter", "文集章节": "Collection chapter",
    "博士论文": "PhD thesis", "硕士论文": "Master’s thesis", "技术报告": "Technical report",
    "未发表": "Unpublished", "专利": "Patents", "其他": "Other", "论文": "Papers", "软著": "Software",
    "专利名称": "Patent title", "专利类型": "Patent type", "专利号": "Patent number", "发明人": "Inventors",
    "申请日期": "Filing date", "授权日期": "Grant date", "权利人": "Patent holder", "专利权人": "Patent holder",
    "授权公告号": "Grant number", "软件名称": "Software name", "登记号": "Registration no.",
    "版本号": "Version", "著作权人": "Copyright holder", "开发完成日期": "Completion date", "权利范围": "Scope of rights",
    "等待解析": "Pending", "成功": "Success", "需审核": "Review", "需OCR": "Needs OCR", "失败": "Failed",
    "是": "Yes", "否": "No", "期刊": "Journal", "会议": "Conference", "书籍": "Book", "未确认": "Unconfirmed",
    "发明": "Invention", "实用新型": "Utility model", "外观设计": "Design",
    "发明名称": "Invention title",
    "作者疑似题名续行": "Authors may be part of the title",
    "仅一位署名，请确认是否独著": "One author listed. Check if this is a single-author paper.",
    "作者缺失": "Authors missing",
    "署名含机构、身份标记或省略": "Authors include affiliations, titles or omissions",
    "发明人缺失": "Inventors missing",
    "发明人疑似连写": "Inventor names may need separators",
    "专利号缺失": "Patent number missing",
    "题名缺失或疑似截断": "Title missing or possibly truncated",
    "年份缺失或异常": "Missing or unusual year",
    "缺少有效期刊或会议": "Missing journal or conference",
    "可查新版 PDF": "Check for a newer PDF",
    "缺标题": "Missing title",
    "未查到": "Not found",
    "请核对 DOI": "Check DOI",
    "待核实": "To verify",
    "已有卷期": "Volume and issue available",
    "已有卷页": "Volume and pages available",
    "已有出版年": "Publication year available",
    "仅见在线日期": "Online date only",
    "信息不全": "Incomplete",
    "已跳过": "Skipped",
    "证书文字层": "Certificate text layer",
    "全页和表格编号一致": "Page and table numbers agree",
    "模型分隔与原文一致": "AI name boundaries match the original",
    "姓名待核对": "Check names",
    "专利号待核对": "Check patent number",
    "没有可读取的证书，请先重新定位。": "No readable certificate. Relocate the file first.",
    "证书在读取期间已变更。": "Certificate changed while being read.",
    "证书识别不足或编号冲突，请核对原件。": "Insufficient text or conflicting numbers. Check the original.",
    "专利号校验未通过。": "Invalid patent number.",
    "证书名称与当前记录不同。": "Certificate title differs from this record.",
    "证书编号与当前记录不符。": "Certificate number differs from this record.",
    "未能用记录中的编号核实证书。": "Could not verify the certificate using the recorded number.",
    "缺少可核实的编号、题名或日期等证据。": "Insufficient evidence such as a verifiable number, title or date.",
    "已有姓名及编号，不自动覆盖。": "Existing names and numbers kept.",
    "证书读取失败，请核对原件。": "Could not read certificate. Check the original.",
    "编号与库内或同批其他记录重复。": "Number already in the library or this batch.",
    "文献库已切换，请重新核对。": "Library switched. Review again.",
    "没有可写入的结果或文献库已变更。": "No changes to save or library changed.",
    "证书已变更，请重新核对。": "Certificate changed. Review again.",
    "记录已变化或编号重复，请重新核对。": "Record changed or duplicate number. Review again.",
    "专利未完整写入，已撤回本次修改。": "Incomplete save. Patent changes rolled back.",
    "证书已变更，已撤回本次修改。": "Certificate changed. Changes rolled back.",
    "PaddleOCR 暂不可用，保留本机结果": "PaddleOCR unavailable. Local results kept.",
    "大模型未返回可由原文验证的字段": "No AI fields could be verified against the original",
    "大模型暂不可用，保留本机结果": "AI unavailable. Local results kept.",
    "公开题录存在分歧": "Public metadata sources disagree",
    "DOI 补查失败": "DOI lookup failed",
    "专利编号有冲突或校验失败，请核对证书": "Conflicting or invalid patent numbers. Check the certificate.",
    "在线识别的专利编号冲突或校验失败，请核对原件": "Online OCR returned conflicting or invalid patent numbers. Check the original.",
    "在线识别无法与当前证书对应，请核对原件": "Online OCR did not match this certificate. Check the original.",
    "论文标识或题名存在冲突，请核对原件。": "Conflicting identifiers or titles. Check the original.",
    "索引中的题名或 DOI 与原件不同，请核对。": "The indexed title or DOI differs from the original.",
    "在线 OCR 的题名或 DOI 与原件不符。": "Online OCR returned a different title or DOI.",
    "模型识别的题名与当前论文不符。": "The title returned by AI differs from this paper.",
    "没有可补充或修改的字段。": "No fields to add or update.",
    "未填写期刊名称。": "Missing journal name.",
    "没有找到准确匹配的期刊影响因子。": "No matching journal impact factor found.",
    "本地规范化，保留作者顺序。": "Standardized locally. Author order preserved.",
    "按当前 BibTeX 键规则生成。": "Generated using the current BibTeX key rules.",
    "未发现需要核对的字段，未联网。": "No fields need review. No network requests made.",
    "请先查找或更正 DOI。": "Find or correct the DOI first.",
    "请先补全标题再核对。": "Complete the title before reviewing.",
    "未获得同一 DOI 的记录，请核对 DOI 或稍后重试。": "No matching DOI record. Check the DOI or try again later.",
    "该 DOI 未指向期刊或会议论文，请核实正式出版 DOI。": "This DOI does not identify a journal or conference paper. Check the final DOI.",
    "DOI 格式有误，请先核实。": "Check the DOI format first.",
    "没有 DOI。可在论文详情中使用“查找 DOI”。": "No DOI. Use Find DOI in paper details.",
    "请先填写标题。": "Enter the title first.",
    "未找到匹配的 DOI，请核对题录或网络连接。": "No matching DOI. Check the metadata or network connection.",
    "Crossref 和 OpenAlex 未返回可验证的题录。可打开出版社页面核对 DOI。": "No verifiable metadata from Crossref or OpenAlex. Check the DOI on the publisher page.",
    "返回的 DOI 缺失或与查询不符，已跳过。": "Skipped because the returned DOI was missing or different.",
    "标题明显不符，已跳过。请核实 DOI。": "Title mismatch. Skipped. Check the DOI.",
    "当前 DOI 格式有误，请先核实。未联网。": "Invalid DOI format. No network requests made.",
    "PDF 与当前 DOI 不符，未联网。请先核对附件。": "PDF and DOI differ. No network requests made. Check the file.",
    "PDF 题名明显不符，未联网。请先核对附件。": "PDF title differs. No network requests made. Check the file.",
}


def label(text):
    return _LABELS.get(text, text) if language() == "en" else text
