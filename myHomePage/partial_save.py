"""Save only what changed in admin change forms (low-bandwidth servers).

Network: static/js/admin/admin_form_submit.js does not send fields the user did not
touch. It lists them in ``_unchanged_fields``; ``ChangedFieldsOnlyMixin`` fills them back
in from the database before Django processes the form, exactly as the browser would have
sent them (the field's widget is rendered with the stored value and serialised like a
browser form). Validation, error pages, ``changed_data`` and the audit log therefore
behave as with a full form, and a field someone else changed meanwhile is not
overwritten with the stale copy that was on this page.

Database: on change, only columns whose value differs from the stored row are written
(``save(update_fields=...)``); nothing is written when nothing changed. Models that
override ``save()`` keep the regular full save, in case they derive extra fields there.

``UploadRedirectMiddleware``: uploads sent by XMLHttpRequest (to show progress) would
follow the admin's "saved" redirect inside the request, which consumes the success
message. For those requests a redirect becomes ``{"redirect": url}`` and the page
navigates itself.
"""
from bs4 import BeautifulSoup
from django import forms
from django.contrib.admin.utils import flatten_fieldsets, unquote
from django.db import models
from django.http import JsonResponse

UNCHANGED_KEY = '_unchanged_fields'
UPLOAD_HEADER = 'X-Upload-Progress'


def serialize_widget(html):
    """Name -> list of values that a browser would submit for this rendered widget."""
    data = {}
    soup = BeautifulSoup(html, 'html.parser')
    for el in soup.find_all(['input', 'textarea', 'select']):
        name = el.get('name')
        if not name or el.has_attr('disabled'):
            continue
        if el.name == 'textarea':
            text = el.get_text()
            # A browser drops the newline that directly follows <textarea>.
            if text.startswith('\r\n'):
                text = text[2:]
            elif text.startswith('\n'):
                text = text[1:]
            values = [text]
        elif el.name == 'select':
            options = el.find_all('option')
            values = [o.get('value', o.get_text()) for o in options if o.has_attr('selected')]
            if not values and not el.has_attr('multiple') and options:
                values = [options[0].get('value', options[0].get_text())]
        else:
            kind = (el.get('type') or 'text').lower()
            if kind in ('file', 'submit', 'button', 'image', 'reset'):
                continue
            if kind in ('checkbox', 'radio'):
                if not el.has_attr('checked'):
                    continue
                values = [el.get('value', 'on')]
            else:
                values = [el.get('value', '')]
        data.setdefault(name, []).extend(values)
    return data


class ChangedFieldsOnlyMixin:
    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        if request.method == 'POST' and object_id and UNCHANGED_KEY in request.POST:
            self._restore_unchanged_fields(request, object_id)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def _restore_unchanged_fields(self, request, object_id):
        post = request.POST.copy()
        names = [n for n in post.pop(UNCHANGED_KEY, [''])[0].split(',') if n]
        obj = self.get_object(request, unquote(object_id)) if names else None
        if obj is not None:
            fieldsets = self.get_fieldsets(request, obj)
            form_class = self.get_form(request, obj, change=True, fields=flatten_fieldsets(fieldsets))
            form = form_class(instance=obj)
            for name in names:
                if name not in form.fields or name in post:
                    continue
                for key, values in serialize_widget(str(form[name])).items():
                    if key not in post:
                        post.setlist(key, values)
            request._unchanged_fields = set(names)
        request.POST = post

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        names = getattr(request, '_unchanged_fields', None)
        if not names or not change:
            return form_class

        class UnchangedFieldsForm(form_class):
            # A widget round trip can lose detail (the admin time box drops seconds):
            # fields the user did not send keep their stored value exactly and never
            # count as changed.
            def _post_clean(self):
                for name in names:
                    field = self.fields.get(name)
                    if field is None or name in self._errors or isinstance(field, forms.ModelChoiceField):
                        continue
                    if name in self.cleaned_data:
                        self.cleaned_data[name] = self.get_initial_for_field(field, name)
                super()._post_clean()

            @property
            def changed_data(self):
                return [n for n in super().changed_data if n not in names]

        UnchangedFieldsForm.__name__ = form_class.__name__
        return form_class if not names else UnchangedFieldsForm

    def save_model(self, request, obj, form, change):
        model = type(obj)
        if not change or obj.pk is None or model.save is not models.Model.save:
            return super().save_model(request, obj, form, change)
        fields = [f for f in model._meta.concrete_fields if not f.primary_key]
        stored = model._default_manager.filter(pk=obj.pk).values(*[f.attname for f in fields]).first()
        if stored is None:
            return super().save_model(request, obj, form, change)
        changed = []
        for field in fields:
            current = getattr(obj, field.attname)
            if isinstance(field, models.FileField):
                current = getattr(current, 'name', current) or ''
                before = stored[field.attname] or ''
            else:
                before = stored[field.attname]
            if current != before:
                changed.append(field.name)
        if not changed:
            return None  # nothing to write; many-to-many and inlines are saved separately
        changed += [f.name for f in fields if getattr(f, 'auto_now', False) and f.name not in changed]
        obj.save(update_fields=changed)
        return None


class UploadRedirectMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.headers.get(UPLOAD_HEADER) == '1' and response.status_code in (301, 302, 303) and response.has_header('Location'):
            replacement = JsonResponse({'redirect': response['Location']})
            replacement.cookies = response.cookies
            for header in ('Vary', 'Cache-Control'):
                if response.has_header(header):
                    replacement[header] = response[header]
            return replacement
        return response
