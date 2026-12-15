"""Daily, local-date Excel snapshots for the paper registry. Standard library only."""
import json
import logging
import os
import re
import sqlite3
import string
import tempfile
import threading
from contextlib import closing
from datetime import date
from itertools import chain
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

SPREADSHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml."
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

# key, visible header, column width
PAPERS = [
    ("id", "论文 ID", 10), ("direction", "方向", 16), ("module", "调研模块", 22),
    ("short_name", "论文简称 / 工程方案", 36), ("title", "完整标题 / 来源", 54),
    ("published", "发布日期", 15), ("reference", "arXiv 编号 / 工程引用", 32),
    ("url", "原文链接", 52), ("owner", "归属人", 21), ("last_editor", "最近操作人", 21), ("reading", "阅读状态", 13),
    ("importance", "重要性", 13), ("problem", "核心问题 / 技术路线", 44),
    ("mechanism", "核心机制与创新点", 48), ("evidence", "关键量化证据与适用边界", 48),
    ("notes", "笔记", 42), ("version", "记录版本", 12),
]
OUTPUTS = [
    ("id", "成果 ID", 10), ("paper_id", "论文 ID", 10), ("paper_title", "所属论文", 48),
    ("kind", "成果类型", 12), ("name", "成果名称", 32), ("url", "成果链接", 52),
    ("filename", "上传文件名", 36), ("size", "大小（字节）", 16),
    ("created_at", "登记时间（UTC）", 24),
]
CATEGORIES = [("direction", "方向", 22), ("module", "调研模块", 34)]
LONG_TEXT = [
    ("sheet", "来源工作表", 18), ("row", "来源行", 12), ("column", "字段", 32),
    ("part", "分段序号", 12), ("text", "续接原文", 90),
]


def _snapshot(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        columns = {r[1] for r in db.execute('PRAGMA table_info(papers)')}
        fields = [key if key != 'last_editor' or key in columns else "'' AS last_editor" for key, _, _ in PAPERS]
        papers = db.execute(f"SELECT {','.join(fields)} FROM papers ORDER BY id").fetchall()
        tags = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_tags'").fetchone():
            for ident, direction, module in db.execute('SELECT paper_id,direction,module FROM paper_tags ORDER BY direction,module'):
                tags.setdefault(ident, []).append(f'{direction}-{module}')
        papers = [(*row, '、'.join(tags.get(row['id'], ()))) for row in papers]
        catalog = dict(db.execute("SELECT name,value FROM metadata WHERE name IN ('directions','modules')"))
        modules = json.loads(catalog["modules"])
        categories = [(d, m) for d in dict.fromkeys([*json.loads(catalog["directions"]), *modules])
                      for m in (modules.get(d) or [""])]
        # Do not read attachment BLOBs during a spreadsheet backup.
        outputs = db.execute(
            "SELECT a.id,a.paper_id,COALESCE(NULLIF(p.title,''),p.short_name),"
            "CASE a.kind WHEN 'file' THEN '上传文件' WHEN 'link' THEN '链接' ELSE a.kind END,"
            "a.name,a.url,a.filename,a.size,a.created_at FROM attachments a "
            "LEFT JOIN papers p ON p.id=a.paper_id ORDER BY a.paper_id,a.id"
        ).fetchall()
    return [("论文登记", PAPERS + [("tags", "其他专题标签", 42)], papers), ("方向与子模块", CATEGORIES, categories), ("论文成果", OUTPUTS, outputs)]


def _xml(root):
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _relationships(entries):
    root = ET.Element("Relationships", xmlns=PACKAGE)
    for rel_id, kind, target, external in entries:
        attrs = {"Id": rel_id, "Type": OFFICE + "/" + kind, "Target": target}
        if external:
            attrs["TargetMode"] = "External"
        ET.SubElement(root, "Relationship", attrs)
    return _xml(root)


def _styles():
    # Styles 0–3: default, header, narrative, hyperlink.
    return (f'''<styleSheet xmlns="{SPREADSHEET}"><fonts count="3">
<font><sz val="10"/><name val="Microsoft YaHei"/></font>
<font><b/><sz val="10"/><name val="Microsoft YaHei"/></font>
<font><u/><sz val="10"/><color rgb="FF245E80"/><name val="Microsoft YaHei"/></font>
</fonts><fills count="3"><fill><patternFill patternType="none"/></fill>
<fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFDDDDDD"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>
<border><left/><right/><top/><bottom style="thin"><color rgb="FFE1E1E1"/></bottom><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyAlignment="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>''').encode("utf-8")


_ESCAPES = re.compile(r"_[xX][0-9A-Fa-f]{4}_|[\x00-\x08\x0b-\x0d\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _excel_text(text):
    def replace(match):
        value = match[0]
        return "_x005F_" + value[1:] if len(value) > 1 else f"_x{ord(value):04X}_"
    return _ESCAPES.sub(replace, text)


def _chunks(text):
    # Excel cells hold at most 32,767 UTF-16 code units, including surrogate pairs.
    if len(text) <= 16000 or len(text.encode("utf-16-le", "surrogatepass")) <= 65534:
        return [text]
    return [text[i:i+16000] for i in range(0, len(text), 16000)]


def _write_sheet(book, number, name, columns, records, overflow):
    sheet = ET.Element("worksheet", {"xmlns": SPREADSHEET, "xmlns:r": OFFICE})
    last = string.ascii_uppercase[len(columns)-1] + str(len(records)+1)
    ET.SubElement(sheet, "dimension", ref="A1:" + last)
    view = ET.SubElement(ET.SubElement(sheet, "sheetViews"), "sheetView", workbookViewId="0")
    ET.SubElement(view, "pane", ySplit="1", topLeftCell="A2", activePane="bottomLeft", state="frozen")
    sizes = ET.SubElement(sheet, "cols")
    for i, (_, _, width) in enumerate(columns, 1):
        ET.SubElement(sizes, "col", min=str(i), max=str(i), width=str(width), customWidth="1")
    grid = ET.SubElement(sheet, "sheetData")
    locations = []
    rels = []
    header = [label for _, label, _ in columns]
    for row_num, values in enumerate(chain((header,), records), 1):
        row = ET.SubElement(grid, "row", r=str(row_num))
        if row_num == 1:
            row.attrib.update(ht="26", customHeight="1")
        for index, value in enumerate(values):
            address = string.ascii_uppercase[index] + str(row_num)
            is_link = (row_num > 1 and columns[index][0] == "url" and isinstance(value, str)
                       and value.lower().startswith(("http://", "https://")) and len(value) <= 2079
                       and not re.search(r"[\x00-\x20\ud800-\udfff\ufffe\uffff]", value))
            cell = ET.SubElement(row, "c", r=address, s="1" if row_num == 1 else "3" if is_link else "2")
            if isinstance(value, int):
                ET.SubElement(cell, "v").text = str(value)
                continue
            if value is None or value == "":
                continue
            cell.set("t", "inlineStr")
            parts = _chunks(str(value))
            ET.SubElement(ET.SubElement(cell, "is"), "t", {XML_SPACE: "preserve"}).text = _excel_text(parts[0])
            for seq, part in enumerate(parts[1:], 2):
                overflow.append((name, row_num, columns[index][1], seq, part))
            if is_link:
                rel_id = f"rId{len(rels)+1}"
                locations.append((address, rel_id))
                rels.append((rel_id, "hyperlink", value, True))
    ET.SubElement(sheet, "autoFilter", ref="A1:" + last)
    if locations:
        hyperlinks = ET.SubElement(sheet, "hyperlinks")
        for address, rel_id in locations:
            ET.SubElement(hyperlinks, "hyperlink", {"ref": address, "r:id": rel_id})
        book.writestr(f"xl/worksheets/_rels/sheet{number}.xml.rels", _relationships(rels))
    book.writestr(f"xl/worksheets/sheet{number}.xml", _xml(sheet))


def _write_workbook(destination, sheets, marker):
    overflow = []
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as book:
        book.comment = marker
        for index, (name, columns, rows) in enumerate(sheets, 1):
            _write_sheet(book, index, name, columns, rows, overflow)
        names = [name for name, _, _ in sheets]
        if overflow:
            names.append("长文本续页")
            _write_sheet(book, len(names), names[-1], LONG_TEXT, overflow, [])
        workbook = ET.Element("workbook", {"xmlns": SPREADSHEET, "xmlns:r": OFFICE})
        sheet_list = ET.SubElement(workbook, "sheets")
        content = ET.Element("Types", xmlns=CONTENT_TYPES)
        ET.SubElement(content, "Default", Extension="rels", ContentType="application/vnd.openxmlformats-package.relationships+xml")
        ET.SubElement(content, "Default", Extension="xml", ContentType="application/xml")
        for part, kind in (("/xl/workbook.xml", "sheet.main+xml"), ("/xl/styles.xml", "styles+xml")):
            ET.SubElement(content, "Override", PartName=part, ContentType=MIME + kind)
        rels = []
        for i, name in enumerate(names, 1):
            location = f"worksheets/sheet{i}.xml"
            rel_id = f"rId{i}"
            ET.SubElement(sheet_list, "sheet", {"name": name, "sheetId": str(i), "r:id": rel_id})
            rels.append((rel_id, "worksheet", location, False))
            ET.SubElement(content, "Override", PartName="/xl/" + location, ContentType=MIME + "worksheet+xml")
        rels.append(("rIdStyles", "styles", "styles.xml", False))
        book.writestr("_rels/.rels", _relationships([("rId1", "officeDocument", "xl/workbook.xml", False)]))
        book.writestr("xl/_rels/workbook.xml.rels", _relationships(rels))
        book.writestr("xl/workbook.xml", _xml(workbook))
        book.writestr("xl/styles.xml", _styles())
        book.writestr("[Content_Types].xml", _xml(content))


def _is_snapshot(path, marker):
    try:
        with ZipFile(path) as book:
            return book.comment == marker
    except (BadZipFile, OSError):
        return False


def backup_for_day(db_path, day=None, directory=None):
    """Return the current local day's published snapshot, creating it if needed."""
    day = day or date.today()
    db_path = Path(db_path)
    directory = Path(directory) if directory is not None else db_path.parent.parent / "backups" / "excel"
    directory.mkdir(parents=True, exist_ok=True)
    stem = "论文登记台_" + day.isoformat()
    marker = ("PaperRegistry/daily-xlsx/1/" + day.isoformat()).encode("ascii")
    for existing in directory.glob(stem + "*.xlsx"):
        if _is_snapshot(existing, marker):
            return existing

    sheets = _snapshot(db_path)
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".paper-backup-", suffix=".tmp", delete=False) as temp:
        pending = Path(temp.name)
    try:
        _write_workbook(pending, sheets, marker)
        index = 1
        while True:
            final = directory / ((stem if index == 1 else f"{stem}_{index}") + ".xlsx")
            try:
                # Windows rename and POSIX hard-link publication both reject an existing target.
                if os.name == "nt":
                    os.rename(pending, final)
                else:
                    os.link(pending, final)
                return final
            except FileExistsError:
                if _is_snapshot(final, marker):
                    return final
                index += 1
    finally:
        pending.unlink(missing_ok=True)


class _DailyBackups:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.run, name="daily-excel-backup", daemon=True)
        self.worker.start()

    def run(self):
        completed = None
        while not self.stopping.is_set():
            today = date.today()
            if today != completed:
                try:
                    backup_for_day(self.db_path, today)
                    completed = today
                except (OSError, ValueError, sqlite3.Error, BadZipFile, KeyError, RuntimeError):
                    logging.exception("今日 Excel 备份失败，将在一分钟后重试。")
            self.stopping.wait(60)

    def stop(self):
        self.stopping.set()
        self.worker.join()


def start_excel_backups(db_path):
    """Start a single background scheduler; call the returned handle's stop() on shutdown."""
    return _DailyBackups(db_path)
