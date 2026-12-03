"""Excel export in the layout of the team's tracking sheet ("Data trường Hà Tĩnh Tháng 11.xlsx"):
STT | SĐT | Tên | Lớp | Trường | Nguyện vọng | Tình trạng | Người liên hệ | Note
with the same header style, dotted cell borders and drop-down lists."""
import io
import os

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

HEADERS = ["STT", "SĐT", "Tên", "Lớp", "Trường", "Nguyện vọng", "Tình trạng", "Người liên hệ", "Note"]
WIDTHS = {"A": 7, "B": 22.9, "C": 26, "D": 10, "E": 26.2, "F": 18.2, "G": 18.1, "H": 17.8, "I": 30}

INTEREST = {"dai_hoc": "Du học Đại học", "nghe": "Du học nghề", "khac": "Khác"}
STATUS_LIST = ["Đã liên hệ", "Không liên hệ được"]
SCHOOLS = ["THPT Nguyễn Văn Trỗi", "THPT Nguyễn Đổng Chi", "THPT Nguyễn Trung Thiên", "THPT Nguyễn Du",
           "THPT Nghèn", "THPT Cẩm Xuyên", "THPT Nguyễn Công Trứ"]
STAFF = [s.strip() for s in os.environ.get(
    "EXPORT_STAFF", "Chị Linh,Chị Trà,Duyên,Thùy Anh,Minh Trang,Mai").split(",") if s.strip()]

HEAD_FONT = Font(name="Arial", size=14, bold=True, color="FFFFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="FF0B5394")
HEAD_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
CELL_FONT = Font(name="Arial", size=11)
THIN = Side(style="thin", color="FF000000")
DOT = Side(style="dotted", color="FF000000")
HEAD_BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CELL_BORDER = Border(left=DOT, right=DOT, top=DOT, bottom=DOT)

EXTRA_ROWS = 100  # formatted empty rows (with drop-downs) below the data, for manual additions


def interest_label(value: str | None) -> str:
    keys = [k for k in (value or "").split(",") if k in INTEREST]
    if len(keys) == 3:
        return "cả 3"
    return ", ".join(INTEREST[k] for k in keys)


def _list_validation(items: list[str], rng: str) -> DataValidation | None:
    items = [i.replace(",", " ").replace('"', "") for i in items if i]
    formula = '"' + ",".join(items) + '"'
    if not items or len(formula) > 255:  # Excel's limit for inline lists
        return None
    dv = DataValidation(type="list", formula1=formula, allow_blank=True, showErrorMessage=False)
    dv.add(rng)
    return dv


def build_workbook(records: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Trang tính1"

    for col, title in enumerate(HEADERS, start=1):
        c = ws.cell(row=1, column=col, value=title)
        c.font, c.fill, c.alignment, c.border = HEAD_FONT, HEAD_FILL, HEAD_ALIGN, HEAD_BORDER
    ws["B1"].number_format = "@"
    for col, w in WIDTHS.items():
        ws.column_dimensions[col].width = w

    last = len(records) + 1 + EXTRA_ROWS
    for i, r in enumerate(records, start=1):
        row = i + 1
        values = [i, r.get("sdt") or "", r.get("ten") or "", r.get("lop") or "", r.get("truong") or "",
                  interest_label(r.get("quan_tam")), "", "", ""]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v if v != "" else None)
    for row in range(2, last + 1):
        for col in range(1, len(HEADERS) + 1):
            c = ws.cell(row=row, column=col)
            c.font, c.border = CELL_FONT, CELL_BORDER
            c.alignment = Alignment(vertical="bottom", horizontal="right" if col == 1 else None)
        ws.cell(row=row, column=2).number_format = "@"  # keep the leading 0 of phone numbers
        ws.cell(row=row, column=3).number_format = "@"

    schools = list(dict.fromkeys(SCHOOLS + sorted({r["truong"] for r in records if r.get("truong")})))
    for items, rng in (
        (schools, f"E2:E{last}"),
        (list(INTEREST.values()) + ["cả 3"], f"F2:F{last}"),
        (STATUS_LIST, f"G2:G{last}"),
        (STAFF, f"H2:H{last}"),
    ):
        dv = _list_validation(items, rng)
        if dv is None and items is schools:  # too many schools for an inline list
            dv = _list_validation(SCHOOLS, rng)
        if dv:
            ws.add_data_validation(dv)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
