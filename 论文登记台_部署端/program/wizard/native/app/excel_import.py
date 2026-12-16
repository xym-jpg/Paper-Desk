"""Read the PaperDesk input sheet without Excel or third-party server packages."""
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

import excel_backup

MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
TEMPLATE = Path(__file__).with_name('paper-import.xlsx')
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 500
REQUIRED = {'论文名称': 'title', '原文链接': 'url', '调研方向': 'direction', '调研模块': 'module'}
FIELDS = {**REQUIRED, '归属人': 'owner', '阅读状态': 'reading', '重要性': 'importance',
          '发布日期': 'published', '其他专题标签': 'tags', '论文简称': 'short_name',
          'arXiv 编号 / 工程引用': 'reference', '核心问题 / 技术路线': 'problem',
          '核心机制与创新点': 'mechanism', '关键量化证据与适用边界': 'evidence', '阅读笔记': 'notes'}


def template(catalog):
    """Replace only the third tab's examples, always writing names as literal text."""
    pairs = [(d, m, f'{d}-{m}') for d in catalog['directions'] for m in catalog['modules'][d]]
    output = BytesIO()
    part = 'xl/worksheets/sheet3.xml'
    with ZipFile(TEMPLATE) as source, ZipFile(output, 'w', ZIP_DEFLATED) as dest:
        sheet = ET.fromstring(source.read(part))
        grid = sheet.find('{*}sheetData')
        note = grid.find(".//{*}c[@r='B5']/{*}v")
        note.text = ('复制同一行的方向和模块到“论文导入”。如需额外分类，请复制对应专题标签。'
                     if pairs else '本站暂无可用分类，请联系分类管理员添加方向和模块后重新下载。')
        style = grid.find(".//{*}c[@r='B7']").get('s')
        for row in list(grid):
            if int(row.get('r')) >= 7:
                grid.remove(row)
        ns = '{' + excel_backup.SPREADSHEET + '}'
        for number, values in enumerate(pairs, 7):
            row = ET.SubElement(grid, ns + 'row', r=str(number), ht='14', customHeight='1')
            for col, value in zip('BCD', values):
                cell = ET.SubElement(row, ns + 'c', r=f'{col}{number}', s=style, t='inlineStr')
                ET.SubElement(ET.SubElement(cell, ns + 'is'), ns + 't').text = excel_backup._excel_text(value)
        for name in source.namelist():
            dest.writestr(name, ET.tostring(sheet, encoding='utf-8') if name == part else source.read(name))
    return output.getvalue()


def _xml(book, name):
    # Never extract paths, follow external links or expand document-defined entities.
    raw = book.read(name)
    if raw.count(b'<') > 200000:
        raise ValueError('表格结构过大，请仅保留需要导入的行和列。')
    if b'\x00' in raw or b'<!DOCTYPE' in raw or b'<!ENTITY' in raw:
        raise ValueError('表格 XML 格式不受支持，请使用下载的模板。')
    return ET.fromstring(raw.decode('utf-8-sig'))


def _input_sheet(book):
    workbook = _xml(book, 'xl/workbook.xml')
    props = workbook.find('{*}workbookPr')
    mac_dates = props is not None and props.get('date1904') in ('1', 'true')
    sheets = workbook.findall('{*}sheets/{*}sheet')
    if not sheets:
        raise ValueError('文件中没有工作表。')
    sheet = next((s for s in sheets if s.get('name') == '论文导入'), sheets[0])
    ident = sheet.attrib['{' + excel_backup.OFFICE + '}id']
    for rel in _xml(book, 'xl/_rels/workbook.xml.rels'):
        if rel.get('Id') == ident and rel.get('TargetMode') != 'External':
            path = rel.attrib['Target']
            path = path[1:] if path.startswith('/') else 'xl/' + path
            if re.fullmatch(r'xl/worksheets/[^/\\]+\.xml', path):
                return _xml(book, path), mac_dates
    raise ValueError('找不到论文导入工作表，请重新下载模板。')


def _text(node):
    # Plain strings or rich-text runs, excluding phonetic guides.
    if node is None:
        return ''
    return ''.join(t.text or '' for t in node.findall('{*}t') + node.findall('{*}r/{*}t'))


def _cell(cell, strings):
    kind = cell.get('t', 'n')
    if cell.find('{*}f') is not None or kind in ('e', 'b'):
        return None
    value = cell.findtext('{*}v', '')
    if kind == 's':
        if not value.isdecimal() or int(value) >= len(strings):
            raise ValueError('表格中的文本索引无效。')
        value = strings[int(value)]
    elif kind == 'inlineStr':
        value = _text(cell.find('{*}is'))
    return value.strip()


def _date(value, mac_dates, numeric):
    try:
        if numeric and re.fullmatch(r'\d{1,7}(?:\.\d+)?', value):
            serial = int(value.split('.')[0])
            # In the 1900 system, serial 60 refers to a non-existent leap day.
            if not mac_dates and serial in (0, 60):
                raise ValueError
            base = date(1904, 1, 1) if mac_dates else date(1899, 12, 31)
            return (base + timedelta(days=serial - int(not mac_dates and serial > 60))).isoformat()
        match = re.fullmatch(r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:T00:00:00(?:\.0+)?Z?)?', value)
        if match:
            return date(*map(int, match.groups())).isoformat()
    except (ValueError, OverflowError):
        pass
    raise ValueError('发布日期无效，请填写 Excel 日期或 YYYY-MM-DD。')


def _headers(values):
    columns = {}
    for col, text in values.items():
        label = re.sub(r'[（(](必填|选填)[）)]$', '', text or '').strip()
        if label not in FIELDS:
            raise ValueError(f'无法识别 {col} 列表头，请保留模板列名。')
        if FIELDS[label] in columns.values():
            raise ValueError(f'表头“{label}”重复。')
        columns[col] = FIELDS[label]
    missing = [k for k, v in REQUIRED.items() if v not in columns.values()]
    if missing:
        raise ValueError('缺少必填列“' + '、'.join(missing) + '”。')
    return columns


def _records(sheet, strings, mac_dates):
    columns = None
    records = []
    previous = total = 0
    for row in sheet.iterfind('{*}sheetData/{*}row'):
        number = int(row.get('r', previous + 1))
        if not previous < number <= 1048576:
            raise ValueError('Excel 行号无效或重复。')
        previous = number
        values = {}
        numeric_date = False
        for cell in row.iterfind('{*}c'):
            ref = re.fullmatch(r'([A-Z]{1,3})([0-9]+)', cell.get('r', ''))
            if not ref or int(ref[2]) != number or ref[1] in values:
                raise ValueError(f'第 {number} 行有无效或重复的单元格位置。')
            if columns and columns.get(ref[1]) == 'published':
                numeric_date = cell.get('t', 'n') == 'n'
            value = _cell(cell, strings)
            if value != '':
                total += len(value or '')
                if total > MAX_BYTES:
                    raise ValueError('表格文本过多，请拆分后导入。')
                values[ref[1]] = value
        if not values:
            continue
        if columns is None:
            if number > 10:
                break
            if any((v or '').startswith(tuple(REQUIRED)) for v in values.values()):
                columns = _headers(values)
            continue
        if len(records) >= MAX_ROWS:
            raise ValueError(f'每次最多导入 {MAX_ROWS} 篇，请拆分表格。')
        data = {columns[c]: v for c, v in values.items() if c in columns and v is not None}
        error = ''
        if values.keys() - columns.keys():
            error = '有内容位于表头之外，请检查列位置。'
        elif None in values.values():
            error = '含公式、错误值或布尔值，请改为文本或粘贴为值。'
        elif data.get('published'):
            try:
                data['published'] = _date(data['published'], mac_dates, numeric_date)
            except ValueError as exc:
                error = str(exc)
        records.append((number, data, error))
    if columns is None:
        raise ValueError('未找到论文导入表头，请使用下载的 .xlsx 模板。')
    if not records:
        raise ValueError('没有可导入的论文，请在表头下方填写数据。')
    return records


def read(content):
    if len(content) > MAX_BYTES:
        raise ValueError('每份 Excel 文件不能超过 5 MB。')
    try:
        with ZipFile(BytesIO(content)) as book:
            files = book.infolist()
            if (len(files) > 256 or len(set(book.namelist())) != len(files)
                    or sum(f.file_size for f in files) > 16 * 1024 * 1024
                    or any(f.flag_bits & 1 or f.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                           for f in files)):
                raise ValueError('文件加密、内容过大或格式不受支持，请使用模板并拆分导入。')
            sheet, mac_dates = _input_sheet(book)
            strings = []
            if 'xl/sharedStrings.xml' in book.namelist():
                strings = [_text(s) for s in _xml(book, 'xl/sharedStrings.xml').iterfind('{*}si')]
            return _records(sheet, strings, mac_dates)
    except (BadZipFile, KeyError, ET.ParseError, UnicodeError, zlib.error, OSError,
            EOFError, NotImplementedError, OverflowError) as exc:
        raise ValueError('无法读取表格，请使用未加密的 .xlsx 模板。') from exc
