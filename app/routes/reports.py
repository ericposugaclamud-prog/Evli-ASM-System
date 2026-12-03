import csv
import io
from collections import OrderedDict
from datetime import datetime

from flask import Blueprint, Response, abort, current_app, g, render_template, request, send_file

from ..db import audit, get_db, get_setting
from ..security import can, perm_required
from ..services import pdfs
from ..services.common import masters
from ..services.reports import REPORTS

bp = Blueprint("reports", __name__)


def _safe(v):
    """Neutralise spreadsheet formula injection (cells starting with = + - @ are treated as text by Excel)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _filters_text(args):
    skip = ("format", "dl", "page", "sort", "dir")
    return "; ".join("%s=%s" % (k, v) for k, v in args.items() if v and k not in skip) or "none"


def _fmt(v, kind):
    if v is None:
        return ""
    if kind == "money":
        try:
            return "{:,.2f}".format(float(v))
        except (TypeError, ValueError):
            return str(v)
    return str(v)


@bp.route("/reports")
@perm_required("reports")
def index():
    groups = OrderedDict()
    from ..security import purchase_scope
    show_purchasing = purchase_scope()[0]
    from ..services.reports import REPORT_PERMS
    for key, (grp, title, _f, filt) in REPORTS.items():
        if grp == "Purchasing" and not show_purchasing:
            continue
        if key in REPORT_PERMS and not can(REPORT_PERMS[key]):
            continue                                 # not even listed
        groups.setdefault(grp, []).append((key, title, filt))
    return render_template("reports/index.html", groups=groups)


@bp.route("/reports/<key>")
@perm_required("reports")
def run(key):
    if key not in REPORTS:
        abort(404)
    grp, title, fn, filt = REPORTS[key]
    from ..services.reports import REPORT_PERMS
    if key in REPORT_PERMS and not can(REPORT_PERMS[key]):
        from ..security import log_denied
        log_denied("report %s needs the '%s' permission" % (key, REPORT_PERMS[key]))
        abort(403)
    fmt_req = request.args.get("format", "html")
    if fmt_req in ("csv", "xlsx", "pdf"):
        g.scope_action = "export"
    if fmt_req in ("csv", "xlsx", "pdf") and not can("export"):
        from ..security import log_denied
        log_denied("export of report %s refused" % key)
        abort(403)
    d = get_db()
    cols, rows, totals = fn(d, request.args)
    fmt = request.args.get("format", "html")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    sub = "%s - generated %s by %s" % (title, stamp, g.user["full_name"])
    if fmt in ("csv", "xlsx", "pdf"):
        with d.tx():
            audit("Report exported", "Reports", key, fmt.upper())
    if fmt == "csv":
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow([c[0] for c in cols])
        for r in rows:
            w.writerow(["" if v is None else _safe(v) for v in r])
        return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=%s.csv" % key})
    if fmt == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        wb = Workbook()
        ws = wb.active
        ws.title = "".join(ch for ch in title if ch not in "\\/?*[]:")[:30]
        ws.append([get_setting("org_name") + " - " + title])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append(["Generated " + stamp + " by " + g.user["full_name"] + " | Filters: " + _filters_text(request.args)])
        ws.append([])
        ws.append([c[0] for c in cols])
        for cell in ws[4]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="14284B")
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        for r in rows:
            ws.append(["" if v is None else _safe(v) for v in r])
        for i, (_l, _k, kind) in enumerate(cols, start=1):
            letter = ws.cell(row=4, column=i).column_letter
            width = max([len(str(ws.cell(row=rr, column=i).value or "")) for rr in range(4, min(ws.max_row, 200) + 1)] + [8])
            ws.column_dimensions[letter].width = min(width + 2, 48)
            if kind == "money":
                for rr in range(5, ws.max_row + 1):
                    ws.cell(row=rr, column=i).number_format = "#,##0.00"
        ws.freeze_panes = "A5"
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", download_name="%s.xlsx" % key, as_attachment=True)
    if fmt == "pdf":
        pdf_rows = [[_fmt(v, c[2]) if c[2] != "money" else v for v, c in zip(r, cols)] for r in rows]
        buf = pdfs.table_pdf(title, sub, cols, pdf_rows, current_app.config["ROOT"], totals, get_setting("org_name"),
                             filters=_filters_text(request.args), footer=get_setting("report_footer") or "", brand=get_setting("brand_name") or "")
        return send_file(buf, mimetype="application/pdf", download_name="%s.pdf" % key, as_attachment=request.args.get("dl") == "1")
    shown = [[_fmt(v, c[2]) for v, c in zip(r, cols)] for r in rows[:2000]]
    return render_template("reports/view.html", key=key, title=title, group=grp, cols=cols, rows=shown, total_rows=len(rows), totals=totals,
                           filterable=filt, floors=[r[0] for r in d.all("SELECT DISTINCT floor FROM rooms ORDER BY floor")], rooms=d.all("SELECT id, room_no, floor FROM rooms WHERE active=1 ORDER BY floor, room_no"), m=masters(d), args=request.args, stamp=stamp, filters_text=_filters_text(request.args), qs={k: v for k, v in request.args.items() if k != 'format'})
