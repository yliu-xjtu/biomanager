# BioManager - 本地文献管理工具

BioManager 是一款本地文献管理工具，帮助科研人员管理论文、专利和软著等学术成果。无需云端同步，所有数据存储在本地SQLite数据库中。

## 功能特性

### 论文管理
- 自动扫描本地PDF文件，提取元数据（标题、作者、年份、期刊等）
- 拖拽pdf文件到软件中，可以自动导入到当前数据库所在文件夹下并解析
- **手动添加论文**：通过DOI或标题搜索，自动获取元数据，支持PDF下载
- 使用 Crossref 和 OpenAlex 查找 DOI，核对后按字段补全题录
- 在本地预览作者及出版物名称的格式修正，保留原有作者顺序
- 支持OCR识别扫描版PDF
- 导出BibTeX、RIS、GB/T 7714格式引用
- 期刊影响因子查询（支持批量选中文献后，批量更新文献的影响因子信息）
- 全文搜索功能
- 检查历史重复论文，逐项核对后合并，重新定位失效附件

### 专利管理
- 自动识别专利证书PDF
- OCR提取专利信息（专利号、发明人、授权日期等）
- 支持标签分类

### 软著管理
- 自动识别软著证书
- OCR提取软著信息（登记号、著作权人等）
- 支持标签分类

### 其他功能
- 深色/浅色主题切换
- 统计报表（年度发文、期刊分布等）
- 数据库备份与恢复
- 代理设置支持

## 截图

![image-20260204195923759](img/UI.png)

## 安装与使用

### 方式一：直接运行（Windows）

1. 下载 `dist/BioManager.exe`
2. 双击运行即可

### 方式二：从源码运行

#### 环境要求
- Python 3.10 或更高版本
- Windows 10/11（主要测试环境）
- macOS / Linux（理论支持，需自行测试）

#### 安装依赖

```bash
pip install PySide6 PyMuPDF requests matplotlib
```

| 依赖包 | 用途 |
|--------|------|
| PySide6 | GUI框架 |
| PyMuPDF (fitz) | PDF解析与文本提取 |
| requests | HTTP请求（DOI解析、OCR） |
| matplotlib | 统计图表绘制 |

#### 运行程序

```bash
python app/app.py
```

### 方式三：macOS / Linux 部署

由于项目主要在Windows上开发测试，macOS/Linux用户需要：

1. **安装Python 3.10+**
   ```bash
   # macOS (使用Homebrew)
   brew install python@3.10
   
   # Ubuntu/Debian
   sudo apt install python3.10 python3.10-venv
   ```

2. **创建虚拟环境（推荐）**
   ```bash
   python3 -m venv venv
   source venv/bin/activate  # Linux/macOS
   ```

3. **安装依赖**
   ```bash
   pip install PySide6 PyMuPDF requests matplotlib
   ```

4. **运行程序**
   ```bash
   python app/app.py
   ```

5. **注意事项**
   - macOS可能需要安装额外的Qt依赖
   - 文件路径使用正斜杠 `/`
   - 双击附件会调用系统默认程序，请先设置 PDF 阅读器和图片查看器

### 打包为可执行文件

```bash
pip install pyinstaller
pyinstaller build.spec
```

Windows用户可以选择双击`build.bat`自行打包。

打包后的文件位于 `dist/BioManager.exe`（Windows）。

## OCR配置

本项目使用百度PaddleOCR服务进行OCR识别。

### 获取API

1. 访问 [百度PaddleOCR](https://aistudio.baidu.com/paddleocr)
2. 注册/登录账号
3. 创建应用，获取API URL和API Key

### 配置方法

**方法一：通过界面配置（推荐）**
1. 打开程序，点击菜单 `设置 → 扫描设置`
2. 在OCR设置区域填入API URL和API Key
3. 点击"测试OCR服务"验证配置
4. 点击"保存"

**方法二：编辑配置文件**

编辑 `config.py`：
```python
OCR_API_KEY = "your-api-key"
OCR_API_URL = "https://xxx.aistudio-app.com/layout-parsing"
```

### 备选方案：Tesseract OCR

如果不想使用在线OCR服务，可以安装本地Tesseract：

1. 下载安装 [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki)
2. 在设置中填入Tesseract路径
3. 程序会在在线OCR不可用时自动回退到Tesseract

## 使用说明

### 首次使用

1. 启动程序，选择"新建数据库"
2. 选择存放文献的文件夹（数据库将创建在该文件夹下）
3. 程序自动扫描文件夹中的PDF文件
4. 扫描完成后，文献显示在主界面

### 重复导入和重新扫描

- **F5** 重新扫描当前数据库所在目录。“扫描文件夹”也可以单独扫描子目录。点击“停止扫描”后会处理完当前文件并保留已经导入的内容。
- 导入论文时按文件内容（SHA-256）和 DOI 识别已有条目。相同 DOI 的大小写和常见 URL 写法视为同一标识。不同文件缺少 DOI 时不会据此合并，也不会只按标题合并。
- 库内同一篇论文的多个 PDF 可以保留各自的路径，列表显示一行。再次拖入已收录的同一份 PDF 会复用库内文件。同名但内容不同的外部文件会另取文件名。
- 跨系统迁移后，扫描和拖入会识别旧库相对路径中的另一种目录分隔符。拖入新文件或重命名时，会避开仍登记在其他条目下的失效附件路径。
- 重新扫描已绑定的路径时保留原条目的人工修改。若用不同论文替换了同一路径的文件，请核对附件及文献信息。已有的重复记录不会被批量合并或删除。

### 核对论文题录

扫描时，程序从 PDF 属性及首页提取题录，排除参考文献和正文引用中的 DOI。首页出现多个无法区分的 DOI，或 DOI 对应的论文与当前题名明显不符时，程序将其留待核对。仅在后续页面出现的 DOI 需要手动确认。没有明确 DOI 时，程序会结合题名、首作者、年份和刊名评估在线候选。不同 DOI 的前两名相差 5 分以内时，不自动采用。

| 入口 | 操作 |
| --- | --- |
| 论文详情 → 查找 DOI | 有 DOI 时定向查询。没有 DOI 时，使用当前表单的题名、作者、年份等信息检索。证据不足的候选仅供查看。 |
| DOI 或 IF 旁的查询按钮 | 单篇查询会显示字段对照。点 **应用到表单** 后仍可修改，点 **保存** 才写入数据库。 |
| 论文列表多选 → 按DOI更新、更新IF 或 更新BibKey | 核对每篇论文的建议。默认只勾选空缺字段，替换非空值需要单独勾选。已编辑但尚未保存的当前论文会跳过。 |
| 工具 → 规范作者和出版物 | 在论文列表选中待处理记录。离线整理作者分隔符、空白和已知刊名缩写，可逐项采用或勾选全部格式修正。 |

批量写入前会给出补空和替换的数量。确认后，程序会复核记录，并在数据库同目录创建 `*_before_metadata_*.db`。任一写入失败会回滚整批修改。取消查询时，正在进行的网络请求可能需要等待结束，已返回的建议不会写入数据库。

OCR 自动回填仅补充空白字段。修改作者、标题或年份时会保留已有 BibTeX 键。影响因子只采用刊名全称或已知别名匹配的结果，请另行核对数据年度。程序内置的期刊表未随本次改动更新。

### 检查历史文献库

从 **工具 → 文献库检查** 打开。检查只读取本地数据库和附件路径，不调用在线服务。可按标题、作者、DOI、编号或附件路径筛选。双击一行开始核对，取消不会写库。

1. **疑似重复论文** 会列出匹配依据，包括相同的 DOI、关联同一 PDF、库中已记录的 PDF 指纹相同，或规范化标题相同且年份或第一作者一致。短标题、常见占位标题不单独参与题名匹配。同一依据命中超过 32 篇时，只列出最小编号与其余成员的组合，避免产生大量候选。
2. **核对两条记录** 时先选保留的编号。缺项自动补齐，有差异的字段可以逐项选取，点选行可查看完整内容和合并结果。两条非空 DOI 不同时禁止合并。确认后保留主记录的来源、置信度、排序和创建时间，合并标签、附件关联和笔记，保留全文索引，再删除另一条论文记录。每次只处理确认的这一对。
3. **失效附件** 检查每篇论文的所有 PDF 和专利、软著中已填写的证书路径。选择 **重新定位附件**，指定移动或更名后的文件。若同一论文的新路径已被重新扫描，指纹一致且关联、索引均无冲突时，可合并重复的附件关联。整个操作不会移动、覆盖或删除原件。
4. **核对文件内容**。多篇论文共享的 PDF 只允许重连指纹一致的文件。单篇论文的 PDF 指纹不同时需再次确认。指纹不同或缺失时，程序会清除该 PDF 的旧全文索引，标记为待核对。证书没有保存指纹，请人工核对原件。

合并或重新定位前，程序在数据库同目录自动创建 `*_before_merge_*.db` 或 `*_before_relink_*.db`。每次操作都保留独立快照，请留意磁盘空间。备份失败、核对期间记录变化或发现不支持的自定义字段、关联或触发器时会停止写入。需要撤销时，可从 **文件 → 恢复数据库** 选择对应快照。恢复会回退整个数据库，附件原件仍须单独备份。

### 数据库备份和恢复

1. 选择 **文件 → 备份数据库**。推荐使用 SQLite 快照（`.db`），也可导出 `.sql`。数据库包含笔记、标签、索引及文件路径。**PDF 和证书原件需另行备份**，迁移时请保留目录结构。
2. 恢复时先打开目标库，再选择 **文件 → 恢复数据库**。程序会在临时库中校验备份。恢复或重建前，原库会自动保存为同目录下的 `*_before_restore_*.db` 或 `*_before_rebuild_*.db`。备份失败将停止替换。
3. 可以恢复旧版 BioManager 导出的 SQL 文件。旧格式没有结束标记，恢复后请核对记录数量。如果检测到失效的关联或全文索引，只有确认后才会在恢复副本中跳过这些行，原备份保持不变。
4. **重建数据库** 会重新扫描原件，无法从 PDF 还原手工笔记和无附件条目。日常更新请使用 **F5**。

### 手动添加论文

从 **文件 → 添加论文** 打开。离线时可直接填写标题和其他信息，无需先检索。需要从在线结果切换到手工录入时，点击 **清空并手动录入**。手动录入默认不下载 PDF。

如需在线检索，可按以下步骤操作。

1. 点击菜单 **文件 → 添加论文** 或按 `Ctrl+P`
2. 输入论文的DOI（如 `10.1109/xxx`）或标题
3. 点击"搜索"，程序会从Crossref和OpenAlex检索论文信息
4. 从搜索结果中选择正确的论文
5. 可选：勾选"尝试下载PDF"，程序会尝试下载PDF
6. 点击"添加论文"完成

**PDF下载说明**：
- 支持从多个来源下载：IEEE、Elsevier、Springer、Wiley、ACM等
- 如果您的机构购买了数据库订阅，请确保：
  - 已连接校园网或VPN
  - 或在 **设置 → 代理设置** 中配置机构代理
- 开放获取论文会自动通过Unpaywall下载
- 如果下载失败，仍可添加论文条目，稍后通过右键菜单"绑定PDF文件"手动关联

### 绑定PDF文件

对于没有PDF的论文条目，可以后续绑定：

1. 在论文列表中右键点击论文
2. 选择 **"绑定PDF文件..."**
3. 选择本地的PDF文件
4. 完成绑定

### 拖放添加文件

支持直接拖放PDF文件到软件窗口：

1. 从文件管理器中选择一个或多个PDF文件
2. 拖放到BioManager窗口中
3. 文件会自动复制到文献库根目录
4. 根据当前标签页自动解析：
   - **论文标签页**：自动提取元数据、查找DOI
   - **专利标签页**：尝试OCR识别专利证书
   - **软著标签页**：尝试OCR识别软著证书

### 重命名PDF文件

右键点击论文 → **"重命名PDF文件..."** 可以重命名关联的PDF文件。

### 快捷键

| 快捷键 | 功能 |
|--------|------|
| Ctrl+O | 打开数据库 |
| Ctrl+N | 新建数据库 |
| Ctrl+P | 添加论文 |
| Ctrl+W | 关闭数据库 |
| F5 | 刷新数据库 |
| Ctrl+F | 搜索框聚焦 |
| Enter / 双击 | 打开PDF文件 |
| Delete | 删除选中项目 |
| Ctrl+S | 保存修改 |
| Ctrl+1/2/3 | 切换论文/专利/软著标签 |
| Ctrl+Q | 退出程序 |

### 导出格式

- **BibTeX**: 标准BibTeX格式，可导入EndNote、Zotero等
- **RIS**: EndNote/Zotero兼容格式
- **GB/T 7714**: 中文参考文献标准格式

## 项目结构

```
biomanager/
├── app/                 # 程序入口
│   └── app.py
├── ui/                  # 用户界面
│   ├── main_window.py   # 主窗口
│   ├── table_model.py   # 论文表格模型
│   ├── patent_table_model.py   # 专利表格模型
│   ├── software_table_model.py # 软著表格模型
│   ├── detail_panel.py  # 论文详情面板
│   ├── patent_detail_panel.py  # 专利详情面板
│   ├── software_detail_panel.py # 软著详情面板
│   ├── add_paper_dialog.py # 添加论文对话框
│   └── theme.py         # 主题样式
├── core/                # 核心逻辑
│   ├── scanner.py       # 文件扫描
│   ├── extractor.py     # 元数据抽取
│   ├── resolver.py      # DOI在线解析
│   ├── ocr.py           # OCR接口
│   ├── bibtex.py        # BibTeX生成
│   ├── export.py        # 导出功能
│   ├── proxy.py         # 代理配置
│   ├── journal_impact.py # 影响因子查询
│   └── llm_parser.py    # LLM解析
├── db/                  # 数据层
│   ├── schema.sql       # 数据库结构
│   └── database.py      # 数据库操作
├── csl/                 # 引用样式
│   └── gb-t-7714-2015.csl
├── resources/           # 资源文件
│   └── icons/
├── config.py            # 配置文件
├── startup_dialog.py    # 启动对话框
├── build.spec           # PyInstaller打包配置
└── build.bat            # 打包脚本
```

## 常见问题

| 问题 | 解决方案 |
|------|----------|
| 扫描很慢 | 检查网络连接，或配置代理 |
| DOI解析失败 | 检查网络连接和代理设置 |
| OCR按钮无效 | 需配置OCR API（见上方说明） |
| 无法打开PDF | 检查PDF文件路径是否有效 |
| 表格显示乱码 | 检查系统区域设置，程序支持UTF-8 |

## 技术栈

- **GUI**: PySide6 (Qt for Python)
- **数据库**: SQLite3
- **PDF解析**: PyMuPDF (fitz)
- **在线API**: Crossref, OpenAlex
- **OCR**: 百度PaddleOCR / Tesseract
- **图表**: Matplotlib

## 运行回归测试

安装源码运行依赖后，在仓库根目录执行 `python -m unittest discover -s tests -v`。测试使用临时 SQLite 数据库、生成的样例 PDF 和离屏 Qt 窗口，模拟在线检索、下载、OCR 和系统打开文件操作，无需配置 API 密钥。

## 贡献

欢迎提交Issue和Pull Request！

## 许可证

MIT License

## 致谢

- [PySide6](https://doc.qt.io/qtforpython-6/)
- [PyMuPDF](https://pymupdf.readthedocs.io/)
- [Crossref API](https://www.crossref.org/documentation/retrieve-metadata/rest-api/)
- [OpenAlex API](https://docs.openalex.org/)
- [百度PaddleOCR](https://aistudio.baidu.com/paddleocr)
