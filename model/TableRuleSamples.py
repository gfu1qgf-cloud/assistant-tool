"""Local fixtures and merge geometry for the LEX test sheet, never Google I/O."""
from html import escape
from html.parser import HTMLParser
import json

import app_paths
from model.AppDataStorage import data_file
from model.TableRuleTrial import MAX_COLUMNS, MAX_ROWS, validate_grid

MAX_SAMPLE_BYTES = 4 * 1024 * 1024
MAX_HTML_BYTES = 12 * 1024 * 1024
GROUPS = {"review_read": "review", "review_write": "review",
          "task_read": "task", "task_write": "task"}


def positions(merge):
    row, col, height, width = merge
    return ((i, j) for i in range(row, row + height) for j in range(col, col + width))


def validate_merges(merges):
    if not isinstance(merges, (list, tuple)):
        raise ValueError("测试表的合并区域格式有误。")
    indexed = {}
    for area in merges:
        if (not isinstance(area, (list, tuple)) or len(area) != 4
                or any(type(x) is not int for x in area)):
            raise ValueError("测试表的合并区域格式有误。")
        row, col, height, width = area
        if not (0 <= row < row + height <= MAX_ROWS and 0 <= col < col + width <= MAX_COLUMNS
                and height * width > 1):
            raise ValueError("合并单元格超出测试表的行列限制。")
        for cell in positions(area):
            if cell in indexed:
                raise ValueError("测试表存在重叠的合并区域。")
            indexed[cell] = (row, col)
    return indexed


def shift_merges(merges, axis, offset, delta):
    """Translate spans along an inserted/deleted row/column; never modify the input."""
    result = []
    for area in merges:
        info = list(area)
        pos, length = info[axis], info[axis + 2]
        if delta > 0:
            if pos >= offset:
                info[axis] += delta
            elif pos < offset < pos + length:
                info[axis + 2] += delta
        elif offset < pos:
            info[axis] += delta
        elif pos <= offset < pos + length:
            info[axis + 2] += delta
        if min(info[2:]) > 0 and info[2] * info[3] > 1:
            result.append(tuple(info))
    validate_merges(result)
    return result


def _file(kind):
    return data_file(app_paths.DATA_ROOT / "PluginData" / "task_delivery" /
                     ("lex_sample_" + GROUPS[kind] + ".json"))


def _validate(values, merges):
    validate_grid(values)
    if any(not isinstance(value, str) for row in values for value in row):
        raise ValueError("测试样例的单元格必须是文本。")
    occupied = validate_merges(merges)
    if any((i, j) != anchor and i < len(values) and j < len(values[i]) and values[i][j]
           for (i, j), anchor in occupied.items()):
        raise ValueError("合并区域内有被覆盖的内容，请先取消合并再保存。")


def load_sample(kind):
    try:
        stored = _file(kind).read_json()
    except FileNotFoundError:
        return None
    if not isinstance(stored, dict) or stored.get("version") != 1 or stored.get("group") != GROUPS[kind]:
        raise ValueError("无法识别这份测试样例。")
    values, merges = stored.get("values"), stored.get("merges")
    _validate(values, merges)
    return values, [tuple(merge) for merge in merges]


def save_sample(kind, values, merges):
    _validate(values, merges)
    document = {"version": 1, "group": GROUPS[kind], "values": values, "merges": list(merges)}
    if len(json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SAMPLE_BYTES:
        raise ValueError("保存的测试表最多 4 MB；请只保留必要的表头和数据行。")
    _file(kind).write_json(document, separators=(",", ":"))


class _ClipboardTable(HTMLParser):
    """Read only the first HTML table. Attributes other than row/col spans are ignored."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.merges, self.covered = [], [], set()
        self.depth, self.done, self.row, self.col, self.text = 0, False, -1, 0, None
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "table":
            self.depth += 1
        elif self.depth == 1:
            if tag == "tr":
                self.row += 1
                if self.row >= MAX_ROWS:
                    raise ValueError("HTML 表格超出测试表行数限制。")
                self.col = 0
                while len(self.rows) <= self.row:
                    self.rows.append([])
            elif tag in ("td", "th") and self.row >= 0:
                while (self.row, self.col) in self.covered:
                    self.col += 1
                attrs = dict(attrs)
                try:
                    height, width = int(attrs.get("rowspan", 1)), int(attrs.get("colspan", 1))
                except (TypeError, ValueError):
                    raise ValueError("剪贴板里的合并区域格式有误。") from None
                if not (0 <= self.row < self.row+height <= MAX_ROWS
                        and 0 <= self.col < self.col+width <= MAX_COLUMNS):
                    raise ValueError("HTML 表格超出测试表的行列限制。")
                area = (self.row, self.col, height, width)
                for cell in positions(area):
                    if cell in self.covered:
                        raise ValueError("剪贴板里的表格含有重叠的合并区域。")
                    self.covered.add(cell)
                if height * width > 1:
                    self.merges.append(area)
                self.width, self.text = width, []
                self.ignored = 0
            elif self.text is not None and tag in ("script", "style"):
                self.ignored += 1
            elif self.text is not None and tag == "br" and not self.ignored:
                self.text.append("\n")

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == "table" and self.depth:
            self.depth -= 1
            self.done = not self.depth
        elif self.depth == 1 and tag in ("script", "style") and self.ignored:
            self.ignored -= 1
        elif self.depth == 1 and tag in ("td", "th") and self.text is not None:
            cells = self.rows[self.row]
            cells.extend([""] * (self.col + self.width - len(cells)))
            cells[self.col] = "".join(self.text)
            self.col += self.width
            self.text = None

    def handle_data(self, data):
        if self.depth == 1 and self.text is not None and not self.ignored:
            self.text.append(data)


def read_clipboard_table(html):
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError("剪贴板 HTML 太大，无法读取合并信息。")
    table = _ClipboardTable()
    table.feed(html)
    table.close()
    if not table.done or not table.rows or not table.covered:
        return None
    height = max(i for i, _ in table.covered) + 1
    width = max(j for _, j in table.covered) + 1
    table.rows.extend([] for _ in range(height - len(table.rows)))
    for row in table.rows:
        row.extend([""] * (width - len(row)))
    _validate(table.rows, table.merges)
    return table.rows, table.merges


def prefer_clipboard_values(parsed_html, plain):
    """Prefer TSV text where HTML and TSV share geometry; HTML supplies spans."""
    values, merges = parsed_html
    if not plain or len(plain) != len(values) or max(map(len, plain), default=0) != len(values[0]):
        return values, merges
    try:
        _validate(plain, merges)
    except ValueError:
        return values, merges
    return plain, merges


def clipboard_html(values, merges):
    covered = validate_merges(merges)
    by_anchor = {(i, j): (height, width) for i, j, height, width in merges}
    output = ["<table>"]
    for i, row in enumerate(values):
        output.append("<tr>")
        for j, value in enumerate(row):
            if (i, j) in covered and covered[i, j] != (i, j):
                continue
            height, width = by_anchor.get((i, j), (1, 1))
            output.append(f'<td rowspan="{height}" colspan="{width}">' +
                          escape(value).replace("\n", "<br>") + "</td>")
        output.append("</tr>")
    return "".join(output) + "</table>"
