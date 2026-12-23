import logging
import uuid

from django.shortcuts import render, get_object_or_404, redirect
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, JsonResponse
from django.conf import settings
from django.urls import reverse
from functools import wraps
import requests
import cmarkgfm
from cmarkgfm.cmark import Options as cmarkgfmOptions
import bleach
from core.utils import is_url, log_search
from .models import (
    Schema,
    SchemaRef,
    DocumentationItem,
    Organization,
    PermanentURL,
    Implementation,
    PublishedSchemaConflictError,
    APIKey,
)
from .forms import SchemaForm, PermanentURLForm, ManifestUploadForm

MAX_SCHEMA_RESULT_COUNT = 30
MAX_HIGHLIGHTED_CONTENT_LENGTH = 50_000  # About 2,000 lines of formatted JSON

# Pulled these from https://github.com/yourcelf/bleach-allowlist.
# These are the only tags/attributes we'll allow to be rendered from Markdown sources.
MARKDOWN_HTML_TAGS = [
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "b",
    "i",
    "strong",
    "em",
    "tt",
    "p",
    "br",
    "span",
    "div",
    "blockquote",
    "code",
    "pre",
    "hr",
    "ul",
    "ol",
    "li",
    "dd",
    "dt",
    "img",
    "a",
    "sub",
    "sup",
    "table",
    "thead",
    "tbody",
    "th",
    "tr",
    "td",
]
MARKDOWN_HTML_ATTRIBUTES = {
    "*": ["id"],
    "img": ["src", "alt", "title"],
    "a": ["href", "alt", "title"],
}

# ---- Decorators ----


def lookup_schema(function):
    @wraps(function)
    def _wrap_request(request, schema_id, *args, **kwargs):
        schema = get_object_or_404(
            Schema.objects
            .accessible_to(request.user)
            .prefetch_related("schemaref_set")
            .prefetch_related("documentationitem_set"),
            pk=schema_id,
        )

        return function(request, schema=schema, *args, **kwargs)

    return _wrap_request


def require_permanent_url_host(function):
    @wraps(function)
    def _wrap_request(request, *args, **kwargs):
        host = request.get_host()
        # Get rid of any port number
        host = host.split(":", 1)[0]
        if host != settings.PERMANENT_URL_HOST:
            raise Http404

        return function(request, host, *args, **kwargs)

    return _wrap_request


# ---- Helpers ----


def render_markdown(markdown_source_text):
    # Raw HTML is passed through here and sanitized by bleach below.
    html_content = cmarkgfm.github_flavored_markdown_to_html(
        markdown_source_text, options=cmarkgfmOptions.CMARK_OPT_UNSAFE
    )
    sanitized_html_content = bleach.clean(
        html_content, MARKDOWN_HTML_TAGS, MARKDOWN_HTML_ATTRIBUTES, strip=True
    )
    # WARNING: Be careful not to pass any untrusted HTML to mark_safe!
    return mark_safe(sanitized_html_content.strip())


# ---- Views ----


def index(request):
    defined_schemas = (
        Schema.objects
        .public()
        .prefetch_related("schemaref_set")
        .exclude(schemaref__isnull=True)
        .order_by("name")
    )

    search_query = request.GET.get("search_query", None)
    specification_file_type = request.GET.get("specification_file_type", None)
    documentation_role = request.GET.get("documentation_role", None)

    filtered_by_documentation_type = (
        defined_schemas.filter(documentationitem__role=documentation_role)
        if documentation_role
        else defined_schemas
    )

    # If search_query looks like a URL, treat it as an $id lookup
    is_id_value_search = search_query and is_url(search_query)
    id_value_matches = (
        filtered_by_documentation_type.filter(
            schemaref__id_value__iexact=search_query.strip()
        ).distinct()
        if is_id_value_search
        else filtered_by_documentation_type.none()
    )
    has_exact_id_value_match = id_value_matches.exists()

    # If it was an $id lookup with matching results, use them.
    # Otherwise, run a search.
    searched_schemas = (
        id_value_matches
        if is_id_value_search and has_exact_id_value_match
        # Full-text ranked search. When the box is empty, .search() returns the
        # queryset unchanged, preserving the alphabetical browse ordering above.
        else filtered_by_documentation_type.search(search_query)
    )

    filtered_by_specification_file_type = (
        [
            schema
            for schema in searched_schemas
            if any(
                schema_ref.language == specification_file_type
                for schema_ref in schema.schemaref_set.all()
            )
        ]
        if specification_file_type
        else searched_schemas
    )

    if search_query:
        log_search(
            "homepage",
            search_query,
            is_id_value_search,
            has_exact_id_value_match,
            len(filtered_by_specification_file_type),
            specification_file_type=specification_file_type,
            documentation_role=documentation_role,
        )

    return render(
        request,
        "core/index.html",
        {
            "schemas": filtered_by_specification_file_type[:MAX_SCHEMA_RESULT_COUNT],
            "matching_schema_count": len(filtered_by_specification_file_type),
            "documentation_roles": [
                DocumentationItem.DocumentationItemRole.RFC,
                DocumentationItem.DocumentationItemRole.W3C,
            ],
        },
    )


@lookup_schema
def schema_detail(request, schema):
    latest_readme = schema.latest_readme()
    latest_readme_content = None
    if latest_readme and latest_readme.is_content_renderable:
        try:
            response_text = latest_readme.get_content()
            latest_readme_content = (
                render_markdown(response_text)
                if latest_readme.format
                == DocumentationItem.DocumentationItemFormat.Markdown
                else response_text.strip()
            )
        except requests.exceptions.RequestException:
            logging.error(
                f"Failed to fetch README content for schema {schema.id} (url={latest_readme.url})",
                exc_info=True,
            )

    return render(
        request,
        "core/schemas/detail.html",
        {
            "schema": schema,
            "latest_readme": latest_readme,
            "latest_readme_content": latest_readme_content,
            "latest_license": schema.latest_license(),
        },
    )


@lookup_schema
def schema_ref_detail(request, schema, schema_ref_id):
    schema_ref = get_object_or_404(schema.schemaref_set.filter(id=schema_ref_id))
    if schema_ref.is_content_fetchable:
        try:
            text_content = schema_ref.get_content()
            schema_ref.is_too_large_to_highlight = (
                len(text_content) > MAX_HIGHLIGHTED_CONTENT_LENGTH
            )
            if schema_ref.language == "markdown":
                schema_ref.markdown = render_markdown(text_content)
            else:
                schema_ref.content = escape(text_content)
        except requests.exceptions.RequestException:
            logging.error(
                f"Failed to fetch content for schema_ref {schema_ref.id} (url={schema_ref.url})",
                exc_info=True,
            )

    return render(
        request,
        "core/schemas/detail_schema_ref.html",
        {
            "schema": schema,
            "schema_ref": schema_ref,
            "latest_license": schema.latest_license(),
        },
    )


@login_required
def account_profile(request):
    user_schemas = Schema.objects.filter(created_by=request.user)
    return render(request, "account/profile.html", {"user_schemas": user_schemas})


@login_required
def account_api_key(request):
    if request.method == "POST":
        new_api_key = request.user.profile.set_new_api_key()
        return render(request, "account/api_key.html", {"new_api_key": new_api_key})

    return render(request, "account/api_key.html")


@login_required
def account_api_key_delete(request):
    api_key = get_object_or_404(APIKey, profile__user=request.user)

    if request.method == "POST":
        api_key.delete()
        return redirect("account_api_key")

    return render(request, "account/delete_api_key.html", {"api_key": api_key})


@login_required
def account_api_key_replace(request):
    api_key = get_object_or_404(APIKey, profile__user=request.user)
    return render(
        request,
        "account/delete_api_key.html",
        {"api_key": api_key, "is_replacing": True},
    )


# TODO: Refactor to use update_or_create
def _sync_formset_to_reference_items(
    schema, existing_items_queryset, formset, model, attributes, created_by
):
    existing_items_by_id = {item.id: item for item in existing_items_queryset}
    updated_item_ids = set()

    # Create/update items
    for form in formset:
        id = form.cleaned_data.get("id")
        if id:
            db_item = existing_items_by_id[id]
            updated_item_ids.add(id)
        else:
            db_item = model.objects.create(schema=schema, created_by=created_by)
        for attribute in attributes:
            setattr(db_item, attribute, form.cleaned_data.get(attribute))
        db_item.save()

    # Delete items that were removed
    for item in existing_items_queryset:
        if item.id not in updated_item_ids:
            item.delete()


@login_required
def manage_schema(request, schema_id=None):
    schema = (
        get_object_or_404(Schema.objects.filter(created_by=request.user), pk=schema_id)
        if schema_id
        else None
    )

    if request.method == "POST":
        form = SchemaForm(request.POST, schema=schema)
        if form.is_valid():
            schema = (
                schema if schema else Schema.objects.create(created_by=request.user)
            )
            schema.name = form.cleaned_data["name"]
            schema.description = form.cleaned_data["description"]
            schema.save()

            _sync_formset_to_reference_items(
                schema=schema,
                existing_items_queryset=schema.schemaref_set.all(),
                formset=form.schema_refs_formset,
                model=SchemaRef,
                attributes=["name", "url"],
                created_by=request.user,
            )

            latest_readme = schema.latest_readme()
            if latest_readme is None:
                latest_readme = DocumentationItem.objects.create(
                    schema=schema,
                    created_by=request.user,
                    role=DocumentationItem.DocumentationItemRole.README,
                    name="README",
                )
            latest_readme.url = form.cleaned_data["readme_url"]
            latest_readme.format = form.cleaned_data["readme_format"]
            latest_readme.save()

            license_url = form.cleaned_data["license_url"]
            if license_url:
                latest_license = schema.latest_license()
                if latest_license is None:
                    latest_license = DocumentationItem.objects.create(
                        schema=schema,
                        created_by=request.user,
                        role=DocumentationItem.DocumentationItemRole.License,
                        name="License",
                        format=DocumentationItem.DocumentationItemFormat.PlainText,
                    )
                latest_license.url = license_url
                latest_license.save()

            previous_documentation_items = schema.documentationitem_set.exclude(
                role__in=[
                    DocumentationItem.DocumentationItemRole.README,
                    DocumentationItem.DocumentationItemRole.License,
                ]
            ).all()

            _sync_formset_to_reference_items(
                schema=schema,
                existing_items_queryset=previous_documentation_items.all(),
                formset=form.additional_documentation_items_formset,
                model=DocumentationItem,
                attributes=["name", "url", "role", "format"],
                created_by=request.user,
            )

            _sync_formset_to_reference_items(
                schema=schema,
                existing_items_queryset=schema.implementation_set.all(),
                formset=form.implementation_formset,
                model=Implementation,
                attributes=["url", "is_open_source"],
                created_by=request.user,
            )

            return redirect("schema_detail", schema_id=schema.id)

    else:
        form = SchemaForm(schema=schema)

    return render(
        request,
        "core/manage/schema.html",
        {"schema": schema, "is_new": schema is None, "form": form},
    )


@login_required
def manage_schema_manifest(request, schema_id=None):
    schema = (
        get_object_or_404(Schema.objects.filter(created_by=request.user), pk=schema_id)
        if schema_id
        else None
    )
    is_new = schema is None

    if request.method == "POST":
        form = ManifestUploadForm(request.POST, request.FILES, schema=schema)
        if form.is_valid():
            manifest = form.cleaned_data["manifest"]
            # Prevent users from publishing a schema through
            # this view by overriding the manifest's public value.
            if is_new or not schema.published_at:
                manifest |= {"public": False}
            schema = schema or Schema(created_by=request.user)
            try:
                schema.overwrite_from_manifest(manifest)
                return redirect("schema_detail", schema_id=schema.id)
            except ValidationError as e:
                # overwrite_from_manifest rolls back database changes on failure
                # (eg a conflict with another public schema, or an attempt to
                # make a public schema private). Refresh the schema to its
                # persisted state.
                if schema.pk:
                    schema.refresh_from_db()
                form.add_error(
                    "manifest_file"
                    if form.cleaned_data.get("manifest_file")
                    else "manifest_text",
                    e,
                )
    else:
        form = ManifestUploadForm(schema=schema)

    return render(
        request,
        "core/manage/manifest.html",
        {"schema": schema, "is_new": is_new, "form": form},
    )


@login_required
def manage_schema_delete(request, schema_id):
    schema = get_object_or_404(
        Schema.objects.filter(created_by=request.user), pk=schema_id
    )

    if schema.published_at:
        raise PermissionDenied("Public schemas cannot be deleted except by an admin")

    if request.method == "POST":
        schema.delete()
        return redirect("account_profile")

    return render(request, "core/manage/delete_schema.html", {"schema": schema})


@login_required
def manage_schema_publish(request, schema_id):
    schema = get_object_or_404(
        Schema.objects.filter(created_by=request.user).prefetch_related(
            "schemaref_set"
        ),
        id=schema_id,
    )
    conflicting_schema = None
    conflict_reason = None
    try:
        schema.check_for_published_conflicts()
    except PublishedSchemaConflictError as e:
        conflicting_schema = e.conflicting_schema
        conflict_reason = e.reason

    if request.method == "POST":
        if conflicting_schema:
            raise PermissionDenied(
                f"Another public schema has claimed this schema's {conflict_reason}"
            )

        if schema.schemaref_set.count() == 0:
            raise PermissionDenied("Schemas without a definition cannot be published")

        schema.published_at = timezone.now()
        schema.save()
        return redirect("schema_detail", schema_id=schema.id)

    return render(
        request,
        "core/manage/publish_schema.html",
        {
            "schema": schema,
            "conflicting_schema": conflicting_schema,
            "conflict_reason": conflict_reason,
        },
    )


def docs_api(request):
    return render(request, "core/docs/api.html")


def docs_mcp(request):
    return render(request, "core/docs/mcp.html")


def about(request):
    return render(request, "core/about.html")


def terms_of_use(request):
    return render(request, "core/terms_of_use.html")


def privacy_policy(request):
    return render(request, "core/privacy_policy.html")


def organization_detail(request, organization_id):
    organization = get_object_or_404(Organization, id=organization_id)
    return render(
        request,
        "core/organizations/detail.html",
        {
            "organization": organization,
        },
    )


@login_required
def manage_schema_permanent_urls(request, schema_id):
    schema = get_object_or_404(
        Schema.objects.public(),
        id=schema_id,
        created_by=request.user,
    )

    if request.method == "POST":
        form = PermanentURLForm(request.POST, schema=schema)
        if form.is_valid():
            link_type = form.cleaned_data.get("link_type")
            target = form.cleaned_data.get("target")
            target_type, target_id = target.split(":", 1)
            target = (
                schema
                if target_type == "schema"
                else get_object_or_404(SchemaRef, schema=schema, id=target_id)
            )
            if link_type == form.LinkType.UUID:
                PermanentURL.objects.create_from_uuid(
                    created_by=request.user, content_object=target, uuid=uuid.uuid4()
                )
            elif link_type == form.LinkType.EMAIL:
                PermanentURL.objects.create_from_email_suffix(
                    created_by=request.user,
                    content_object=target,
                    suffix=form.cleaned_data.get("suffix"),
                )
            elif (
                request.user.profile.organization
            ):  # link_type == form.LinkType.Organization
                PermanentURL.objects.create_from_org_suffix(
                    created_by=request.user,
                    content_object=target,
                    suffix=form.cleaned_data.get("suffix"),
                )
            if target_type == "schemaref":
                return redirect(
                    "schema_ref_detail", schema_id=schema_id, schema_ref_id=target_id
                )
            return redirect("schema_detail", schema_id=schema_id)

    else:
        link_type_param = request.GET.get("link_type", None)
        if (
            link_type_param == PermanentURLForm.LinkType.ORGANIZATION
            and not request.user.profile.organization
        ):
            link_type_param = None
        target_param = request.GET.get("target", None)
        form = PermanentURLForm(
            schema=schema,
            initial={"link_type": link_type_param, "target": target_param},
        )

    return render(
        request,
        "core/manage/permanent_urls.html",
        {
            "schema": schema,
            "form": form,
        },
    )


@lookup_schema
def schema_export(request, schema):
    manifest = schema.to_manifest()
    response = JsonResponse(manifest, json_dumps_params={"indent": 4})
    # Set the Content-Disposition header to attachment so the browser
    # will actually download the file
    response["Content-Disposition"] = f'attachment; filename="{schema.name}.json"'
    return response


def _permanent_url_redirect(request, permanent_url_query):
    matching_url = get_object_or_404(PermanentURL, url=permanent_url_query)
    if isinstance(matching_url.content_object, Schema):
        schema = matching_url.content_object
        new_path = reverse("schema_detail", kwargs={"schema_id": schema.id})
        redirect_url = settings.SITE_URL + new_path
        return redirect(redirect_url)
    elif isinstance(matching_url.content_object, SchemaRef):
        schema_ref = matching_url.content_object
        new_path = reverse(
            "schema_ref_detail",
            kwargs={"schema_id": schema_ref.schema.id, "schema_ref_id": schema_ref.id},
        )
        redirect_url = settings.SITE_URL + new_path
        return redirect(redirect_url)
    else:
        raise Http404


# All these views match non-secure (http) requests
# to secure (https) values, but that's fine.
# We redirect all http to https in production
# and this way makes local testing easier.
@require_permanent_url_host
def permanent_org_url_redirect(request, host, org_slug, partial_path):
    full_url = f"https://{host}/o/{org_slug}/{partial_path}"
    return _permanent_url_redirect(request, full_url)


@require_permanent_url_host
def permanent_uuid_url_redirect(request, host, uuid):
    full_url = f"https://{host}/u/{uuid}"
    return _permanent_url_redirect(request, full_url)


@require_permanent_url_host
def permanent_email_url_redirect(request, host, email, partial_path):
    full_url = f"https://{host}/e/{email}/{partial_path}"
    return _permanent_url_redirect(request, full_url)
