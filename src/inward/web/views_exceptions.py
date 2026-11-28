"""Critical exceptions screen (28-Nov-2026; rules in inward.core.exceptions)."""
from __future__ import annotations

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from inward.accounts.services import PermissionDenied, modes_for
from inward.core import exceptions as ex
from inward.web.views import needs


@needs("SEARCH_REPORTS")
def exceptions(request):
    modes = modes_for(request.user, ex.RESOLVE)
    return render(request, "web/exceptions.html", {
        "open": ex.rows(), "resolved": ex.rows(resolved=True, limit=50),
        "can_request": bool(modes & {"REQUEST", "APPROVE"}), "direct": "APPROVE" in modes})


@require_POST
@needs(ex.RESOLVE, modes=("REQUEST", "APPROVE"))
def resolve(request, pk):
    try:
        req = ex.request_resolve(request.user, pk, request.POST.get("note", ""))
        if req.status == req.Status.APPROVED:
            messages.success(request, "Exception resolved.")
        else:
            messages.success(request, "Resolution requested. The CFA Manager must approve it (Approvals).")
    except (ex.ExceptionError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("web:exceptions")
