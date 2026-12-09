"""Persist unfinished inputs and hand completed inputs to the commercial services."""
from django.db import transaction
from django.utils import timezone

from security.mfa_policy import is_active_gm_holder
from security.models import AuditAction
from security.services import record_audit_event

from .models import DraftForm, DraftFormKind


class DraftFormConflict(RuntimeError):
    pass


def visible_draft_forms(user, kind):
    forms = DraftForm.objects.filter(kind=kind)
    return forms if is_active_gm_holder(user) else forms.filter(created_by=user)


def _snapshot(draft_form):
    return {
        "kind": draft_form.kind,
        "created_by": draft_form.created_by_id,
        "revision": draft_form.revision,
        "draft_id": draft_form.draft_id,
        "completed_at": draft_form.completed_at,
    }


def _record_change(draft_form, user, action, before=None):
    record_audit_event(
        user=user, action=action, entity="DraftForm", entity_id=draft_form.pk,
        previous_state=before, new_state=_snapshot(draft_form),
    )


@transaction.atomic
def create_draft_form(*, kind, form, user):
    draft_form = DraftForm.objects.create(kind=kind, form=form, created_by=user)
    _record_change(draft_form, user, AuditAction.CREATE)
    return draft_form


def _require_open_revision(draft_form, revision):
    if draft_form.completed_at is not None:
        raise DraftFormConflict("This form has already produced a commercial draft.")
    if revision != draft_form.revision:
        raise DraftFormConflict("The form has changed. Reload it before continuing.")


@transaction.atomic
def save_draft_form(draft_form, *, form, revision, user):
    current = DraftForm.objects.select_for_update().get(pk=draft_form.pk)
    _require_open_revision(current, revision)
    if current.form == form:
        return current
    before = _snapshot(current)
    current.form = form
    current.revision += 1
    current.save(update_fields=["form", "revision", "updated_at"])
    _record_change(current, user, AuditAction.UPDATE, before)
    return current


@transaction.atomic
def complete_draft_form(draft_form, *, revision, validate, create, user):
    current = DraftForm.objects.select_for_update().get(pk=draft_form.pk)
    if current.completed_at is not None:
        draft = current.purchase if current.kind == DraftFormKind.PURCHASE else current.sale
        if draft is None:
            raise DraftFormConflict("The completed draft is unavailable.")
        return draft

    _require_open_revision(current, revision)
    before = _snapshot(current)
    draft = create(user=user, **validate(current.form))
    field = "purchase" if current.kind == DraftFormKind.PURCHASE else "sale"
    setattr(current, field, draft)
    current.completed_at = timezone.now()
    current.revision += 1
    current.save(update_fields=[field, "completed_at", "revision", "updated_at"])
    _record_change(current, user, AuditAction.UPDATE, before)
    return draft
