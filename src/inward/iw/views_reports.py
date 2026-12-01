"""Screen 09 views - reports on screen, SED Excel, report send history (thin; rules in reports.py)."""
from __future__ import annotations

from datetime import date, timedelta

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from inward.accounts.services import role_codes
from inward.iw import reports
from inward.iw.models import MailMessage, ReportRun
from inward.web.views import needs

KINDS = [("register", "Inward Register (Excel)"), ("daily", "Daily status of incomplete IWs"), ("unloading", "Daily unloading collection"), ("sed", "SED report"),
         ("mis", "Monthly MIS")]


def _d(value, default: date) -> date:
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _params(request):
    today = timezone.localdate()
    kind = request.GET.get("r") or request.POST.get("r") or "daily"
    day = _d(request.GET.get("day") or request.POST.get("day"), today)
    d1 = _d(request.GET.get("from") or request.POST.get("from"), today.replace(day=1))
    d2 = _d(request.GET.get("to") or request.POST.get("to"), today)
    month = request.GET.get("month") or request.POST.get("month") or f"{(today.replace(day=1) - timedelta(days=1)):%Y-%m}"
    return kind, day, d1, d2, month


def _build(kind, day, d1, d2, month):
    if kind == "unloading":
        return "iw/reports/_unloading.html", reports.daily_unloading(day), "DAILY_UNL", day.isoformat()
    if kind == "sed":
        return "iw/reports/_sed.html", reports.sed_report(d1, d2), "SED_REPORT", f"{d1}..{d2}"
    if kind == "mis":
        y, m = (int(x) for x in month.split("-"))
        return "iw/reports/_mis.html", reports.monthly_mis(y, m), "MONTHLY_MIS", month
    return "iw/reports/_daily.html", reports.daily_escalation(day), "DAILY_ESC", day.isoformat()


def _register_params(request):
    """Inward Register: from - to, or a month (arrival date); with or without the SED details."""
    q = request.POST if request.method == "POST" else request.GET
    today = timezone.localdate()
    mode = q.get("period") or "range"
    if mode == "month":
        try:
            y, m = (int(x) for x in (q.get("month") or f"{today:%Y-%m}").split("-"))
            d1 = date(y, m, 1)
        except ValueError:
            d1 = today.replace(day=1)
        d2 = (d1.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    else:
        d1 = _d(q.get("from"), today.replace(day=1))
        d2 = _d(q.get("to"), today)
    if d2 < d1:
        d1, d2 = d2, d1
    with_sed = q.get("sed", "1" if request.method == "GET" and "period" not in q else "") == "1"
    return mode, d1, d2, f"{d1:%Y-%m}", with_sed


def _register_render(request, kind):
    from inward.iw import register
    mode, d1, d2, month, with_sed = _register_params(request)
    data = register.build(d1, d2, with_sed)
    if request.GET.get("xlsx"):
        from inward.core import audit
        from inward.web.context import depot_info
        body = register.xlsx(data, depot_info().get("code", ""))
        audit.record("INWARD_REGISTER_DOWNLOADED", "report", "inward_register", user=request.user,
                     after={"from": d1.isoformat(), "to": d2.isoformat(), "sed": with_sed, "iws": len(data["register"])})
        resp = HttpResponse(body, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{register.filename(data)}"'
        return resp
    return render(request, "iw/reports.html", {
        "kinds": KINDS, "kind": kind, "template": "iw/reports/_register.html", "r": data, "mode": mode, "d1": d1,
        "d2": d2, "month": month, "with_sed": with_sed, "my_email": request.user.email,
        "preview": data["register"][:50],
        "reg_mails": MailMessage.objects.filter(purpose=MailMessage.Purpose.INWARD_REGISTER)
        .select_related("created_by").order_by("-created_at")[:10],
        "runs": ReportRun.objects.select_related("mail").order_by("-created_at")[:20], "can_send": False})


@require_POST
@needs("SEARCH_REPORTS")
def register_mail(request):
    """Anybody with Reports access may mail the workbook - to themselves and / or the addresses they type."""
    from inward.core import audit, documents
    from inward.iw import comms, register
    from inward.web.context import depot_info
    mode, d1, d2, month, with_sed = _register_params(request)
    to =comms._clean_emails(request.POST.get("to", ""))
    back = (f"{reverse('iw:reports')}?r=register&period={mode}&from={d1}&to={d2}&month={month}"
            + ("&sed=1" if with_sed else ""))
    if not to:
        messages.error(request, "Enter at least one e-mail address to send the Inward Register to.")
        return redirect(back)
    data = register.build(d1, d2, with_sed)
    body = register.xlsx(data, depot_info().get("code", ""))
    doc = documents.store(body, filename=register.filename(data),
                          content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          doc_type="INWARD_REGISTER", user=request.user)
    s = data["summary"]
    m = comms._queue(None, MailMessage.Purpose.INWARD_REGISTER, None,
                     f"INW-REG {d1}..{d2} {timezone.now():%m%d%H%M%S}", to, [],
                     f"Inward Register - arrivals {d1:%d-%m-%Y} to {d2:%d-%m-%Y}"
                     + ("" if with_sed else " (without SED)") + f" - Depot {comms._branding(None)['depot_code']}",
                     "iw/mail/inward_register.html", {"s": s, "d1": d1, "d2": d2, "with_sed": with_sed,
                                                      "by": request.user.full_name or request.user.username},
                     [doc], request.user)
    audit.record("INWARD_REGISTER_MAILED", "report", "inward_register", user=request.user,
                 after={"from": d1.isoformat(), "to": d2.isoformat(), "sed": with_sed, "recipients": to,
                        "mail": m.pk, "iws": s["iws"]})
    messages.success(request, f"Inward Register queued for e-mail to {', '.join(to)}.")
    return redirect(back)


@needs("SEARCH_REPORTS")
def report_page(request):
    if request.GET.get("r") == "register":
        return _register_render(request, "register")
    kind, day, d1, d2, month = _params(request)
    if kind == "sed" and request.GET.get("xlsx"):
        resp = HttpResponse(reports.sed_xlsx(d1, d2),
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="SED report {d1} to {d2}.xlsx"'
        return resp
    template, data, _, _ = _build(kind, day, d1, d2, month)
    return render(request, "iw/reports.html", {
        "kinds": KINDS, "kind": kind, "template": template, "r": data, "day": day, "d1": d1, "d2": d2,
        "month": month, "runs": ReportRun.objects.select_related("mail").order_by("-created_at")[:20],
        "can_send": bool({"CFA_MANAGER", "ADMINISTRATOR"} & set(role_codes(request.user)))})


@require_POST
@needs("SEARCH_REPORTS")
def report_send(request):
    if not {"CFA_MANAGER", "ADMINISTRATOR"} & set(role_codes(request.user)):
        messages.error(request, "Only the CFA Manager or Administrator can send a report now.")
        return redirect("iw:reports")
    kind, day, d1, d2, month = _params(request)
    _, data, code, period = _build(kind, day, d1, d2, month)
    run = reports.queue_report(code, f"{timezone.now():%m%d%H%M%S}", {"r": data}, request.user)  # manual run
    if run.skipped:
        messages.error(request, f"Not sent: {run.skipped}.")
    else:
        messages.success(request, "Report queued for e-mail to the Notification Master recipients.")
    return redirect(f"{reverse('iw:reports')}?r={kind}")
