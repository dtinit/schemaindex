import logging
from urllib.parse import urlparse
import pytest
import requests
import requests_mock
import json
from tests.factories import (
    SchemaFactory,
    UserFactory,
    SchemaRefFactory,
    DocumentationItemFactory,
    OrganizationSchemaFactory,
    OrganizationSchemaRefFactory,
    PermanentURLFactory,
    ImplementationFactory,
    APIKeyFactory,
)
from core.models import Schema, DocumentationItem, Profile, APIKey
from core.forms import PermanentURLForm
from core.views import MAX_HIGHLIGHTED_CONTENT_LENGTH, render_markdown
from django.test import Client
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from pytest_django.asserts import assertRedirects
from unittest.mock import patch
from utils import assert_schema_matches_manifest


@pytest.mark.django_db
def test_private_schemas_404_to_anonymous():
    schema = SchemaFactory(published_at=None)
    client = Client()
    response = client.get(f"/schemas/{schema.id}", follow=True)
    assert response.status_code == 404


@pytest.mark.django_db
def test_private_schemas_404_to_non_creators():
    schema = SchemaFactory(published_at=None)
    client = Client()
    client.force_login(UserFactory())
    response = client.get(f"/schemas/{schema.id}", follow=True)
    assert response.status_code == 404


@pytest.mark.django_db
def test_private_schemas_accessible_to_creators():
    schema = SchemaFactory(published_at=None)
    client = Client()
    client.force_login(schema.created_by)
    response = client.get(f"/schemas/{schema.id}", follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_published_schemas_listed():
    schema = SchemaFactory()
    # Undefined schemas aren't listed on the homepage
    SchemaRefFactory(schema=schema)
    client = Client()
    response = client.get("/")
    assert response.status_code == 200
    assert schema.name in str(response.content)


@pytest.mark.django_db
def test_private_schemas_not_listed():
    schema = SchemaFactory(published_at=None)
    # Make sure it has a definition so we know published_at
    # is the reason it's not showing up
    SchemaRefFactory(schema=schema)
    client = Client()
    response = client.get("/")
    assert response.status_code == 200
    assert schema.name not in str(response.content)


@pytest.mark.django_db
def test_published_schemas_filterable_by_language():
    json_schema = SchemaFactory()
    SchemaRefFactory(url="http://example.com/schema.json", schema=json_schema)
    xml_schema = SchemaFactory()
    SchemaRefFactory(url="http://example.com/schema.xml", schema=xml_schema)
    client = Client()
    default_response = client.get("/")
    assert json_schema.name in str(default_response.content)
    assert xml_schema.name in str(default_response.content)
    json_filtered_response = client.get("/?specification_file_type=json")
    assert json_schema.name in str(json_filtered_response.content)
    assert xml_schema.name not in str(json_filtered_response.content)
    xml_filtered_response = client.get("/?specification_file_type=xml")
    assert json_schema.name not in str(xml_filtered_response.content)
    assert xml_schema.name in str(xml_filtered_response.content)


@pytest.mark.django_db
def test_published_schemas_filterable_by_documentation_item_role():
    rfc_schema = SchemaFactory()
    SchemaRefFactory(schema=rfc_schema)
    DocumentationItemFactory(
        schema=rfc_schema, role=DocumentationItem.DocumentationItemRole.RFC
    )
    w3c_schema = SchemaFactory()
    SchemaRefFactory(schema=w3c_schema)
    DocumentationItemFactory(
        schema=w3c_schema, role=DocumentationItem.DocumentationItemRole.W3C
    )
    client = Client()
    default_response = client.get("/")
    assert rfc_schema.name in str(default_response.content)
    assert w3c_schema.name in str(default_response.content)
    rfc_filtered_response = client.get(
        f"/?documentation_role={DocumentationItem.DocumentationItemRole.RFC.value}"
    )
    assert rfc_schema.name in str(rfc_filtered_response.content)
    assert w3c_schema.name not in str(rfc_filtered_response.content)
    w3c_filtered_response = client.get(
        f"/?documentation_role={DocumentationItem.DocumentationItemRole.W3C.value}"
    )
    assert rfc_schema.name not in str(w3c_filtered_response.content)
    assert w3c_schema.name in str(w3c_filtered_response.content)


@pytest.mark.django_db
def test_published_schemas_searchable_by_name():
    matching_schema = SchemaFactory(name="Matching Schema")
    SchemaRefFactory(schema=matching_schema)
    other_schema = SchemaFactory(name="Other Schema")
    SchemaRefFactory(schema=other_schema)
    client = Client()
    default_response = client.get("/")
    assert matching_schema.name in str(default_response.content)
    assert other_schema.name in str(default_response.content)
    searched_response = client.get("/?search_query=matching")
    assert matching_schema.name in str(searched_response.content)
    assert other_schema.name not in str(searched_response.content)


@pytest.mark.django_db
def test_private_schemas_with_published_urls_cannot_be_published():
    public_schema = SchemaFactory()
    public_schema_ref = SchemaRefFactory(schema=public_schema)
    private_schema = SchemaFactory(published_at=None)
    SchemaRefFactory(schema=private_schema, url=public_schema_ref.url)
    client = Client()
    client.force_login(private_schema.created_by)
    get_response = client.get(f"/manage/schema/{private_schema.id}/publish")
    assert get_response.status_code == 200
    assert "Schema URL already in use" in str(get_response.content)
    post_response = client.post(f"/manage/schema/{private_schema.id}/publish")
    assert post_response.status_code == 403
    private_schema.refresh_from_db()
    assert private_schema.published_at is None


@pytest.mark.django_db
def test_private_schemas_with_published_names_cannot_be_published():
    SchemaFactory(name="Taken Name")
    private_schema = SchemaFactory(name="taken name", published_at=None)
    SchemaRefFactory(schema=private_schema)
    client = Client()
    client.force_login(private_schema.created_by)
    get_response = client.get(f"/manage/schema/{private_schema.id}/publish")
    assert get_response.status_code == 200
    assert "Schema name already in use" in str(get_response.content)
    post_response = client.post(f"/manage/schema/{private_schema.id}/publish")
    assert post_response.status_code == 403
    private_schema.refresh_from_db()
    assert private_schema.published_at is None


@pytest.mark.django_db
def test_private_schemas_with_published_id_values_cannot_be_published():
    public_schema = SchemaFactory()
    private_schema = SchemaFactory(published_at=None)
    mock_id_value = "http://example.com/id"
    public_schema_ref_url = "http://example.com/definition.json"
    private_schema_ref_url = "http://example.com/definition2.json"
    with requests_mock.Mocker() as m:
        m.get(public_schema_ref_url, text=f'{{"$id": "{mock_id_value}"}}')
        m.get(private_schema_ref_url, text=f'{{"$id": "{mock_id_value}"}}')
        SchemaRefFactory(schema=public_schema, url=public_schema_ref_url)
        SchemaRefFactory(schema=private_schema, url=private_schema_ref_url)

    client = Client()
    client.force_login(private_schema.created_by)
    get_response = client.get(f"/manage/schema/{private_schema.id}/publish")
    assert get_response.status_code == 200
    assert "Schema $id already in use" in str(get_response.content)
    post_response = client.post(f"/manage/schema/{private_schema.id}/publish")
    assert post_response.status_code == 403
    private_schema.refresh_from_db()
    assert private_schema.published_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "existing_url, attempted_url",
    [
        [
            "https://github.com/userorg/reponame/blob/branch/path/to/file.json",
            "https://raw.githubusercontent.com/userorg/reponame/refs/heads/branch/path/to/file.json",
        ],
        [
            "https://raw.githubusercontent.com/userorg/reponame/refs/heads/branch/path/to/file.json",
            "https://github.com/userorg/reponame/blob/branch/path/to/file.json",
        ],
    ],
)
def test_private_schemas_with_equivalent_published_github_urls_cannot_be_published(
    existing_url, attempted_url
):
    public_schema = SchemaFactory()
    SchemaRefFactory(schema=public_schema, url=existing_url)
    private_schema = SchemaFactory(published_at=None)
    SchemaRefFactory(schema=private_schema, url=attempted_url)
    client = Client()
    client.force_login(private_schema.created_by)
    get_response = client.get(f"/manage/schema/{private_schema.id}/publish")
    assert get_response.status_code == 200
    assert "Schema URL already in use" in str(get_response.content)
    post_response = client.post(f"/manage/schema/{private_schema.id}/publish")
    assert post_response.status_code == 403
    private_schema.refresh_from_db()
    assert private_schema.published_at is None


@pytest.mark.django_db
def test_private_schemas_with_new_urls_can_be_published():
    schema = SchemaFactory(published_at=None)
    schema_ref = SchemaRefFactory(schema=schema)
    client = Client()
    client.force_login(schema.created_by)
    get_response = client.get(f"/manage/schema/{schema.id}/publish")
    assert get_response.status_code == 200
    assert "Schema URL already in use" not in str(get_response.content)
    with requests_mock.Mocker() as m:
        m.get(schema_ref.url, text="{}")
        post_response = client.post(f"/manage/schema/{schema.id}/publish", follow=True)
        assert post_response.status_code == 200

    schema.refresh_from_db()
    assert schema.published_at is not None


@pytest.mark.django_db
def test_private_schemas_can_be_deleted():
    schema = SchemaFactory(published_at=None)
    client = Client()
    client.force_login(schema.created_by)
    get_response = client.get(f"/manage/schema/{schema.id}/delete")
    assert get_response.status_code == 200
    post_response = client.post(f"/manage/schema/{schema.id}/delete", follow=True)
    assert post_response.status_code == 200
    assert not Schema.objects.filter(id=schema.id).exists()


@pytest.mark.django_db
def test_published_schemas_cannot_be_deleted():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    get_response = client.get(f"/manage/schema/{schema.id}/delete")
    assert get_response.status_code == 403
    post_response = client.post(f"/manage/schema/{schema.id}/delete", follow=True)
    assert post_response.status_code == 403
    assert Schema.objects.filter(id=schema.id).exists()


@pytest.mark.django_db
def test_invalid_permanent_urls_404():
    client = Client()
    response = client.get("/o/bad/path")
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "link_type,suffix",
    [
        [PermanentURLForm.LinkType.UUID, "unused"],
        [PermanentURLForm.LinkType.EMAIL, "test_suffix"],
        [PermanentURLForm.LinkType.ORGANIZATION, "test_suffix"],
    ],
)
def test_matching_permanent_urls_redirect_to_schemas(link_type, suffix):
    schema = OrganizationSchemaFactory()
    permanent_url = PermanentURLFactory(
        content_object=schema, link_type=link_type, suffix=suffix
    )
    permant_url_path = urlparse(permanent_url.url).path
    client = Client()
    response = client.get(permant_url_path, follow=True)
    assert response.status_code == 200
    assertRedirects(response, f"http://testserver/schemas/{schema.id}")


@pytest.mark.django_db
@pytest.mark.django_db
@pytest.mark.parametrize(
    "link_type,suffix",
    [
        [PermanentURLForm.LinkType.UUID, "unused"],
        [PermanentURLForm.LinkType.EMAIL, "test_suffix"],
        [PermanentURLForm.LinkType.ORGANIZATION, "test_suffix"],
    ],
)
def test_matching_permanent_urls_redirect_to_schema_refs(link_type, suffix):
    schema_ref = OrganizationSchemaRefFactory()
    permanent_url = PermanentURLFactory(
        content_object=schema_ref, link_type=link_type, suffix=suffix
    )
    permant_url_path = urlparse(permanent_url.url).path
    client = Client()
    with requests_mock.Mocker() as m:
        m.get(schema_ref.url, text="{}")
        response = client.get(permant_url_path, follow=True)
        assert response.status_code == 200
        assertRedirects(
            response,
            f"http://testserver/schemas/{schema_ref.schema.id}/definition/{schema_ref.id}",
        )


@pytest.mark.django_db
def test_permanent_urlmanagement_form_404_for_private_schema():
    schema = SchemaFactory(published_at=None)
    client = Client()
    client.force_login(schema.created_by)
    response = client.get(f"/schemas/{schema.id}/permanent-urls", follow=True)
    assert response.status_code == 404


@pytest.mark.django_db
def test_saving_schemas_preserves_existing_reference_items():
    schema = SchemaFactory()
    schema_ref = SchemaRefFactory(schema=schema, url="https://example.com/file.json")
    documentation_item = DocumentationItemFactory(schema=schema, role=None)
    client = Client()
    client.force_login(schema.created_by)
    new_schema_ref_name = "NEW " + schema_ref.name if schema_ref.name else "NEW NAME"
    new_documentation_item_name = "NEW " + documentation_item.name
    with requests_mock.Mocker() as m:
        m.get(schema_ref.url, text="{}")
        m.get("https://example.com", text="{}")
        client.post(
            f"/manage/schema/{schema.id}",
            {
                "name": schema.name,
                "schema_refs-0-id": schema_ref.id,
                "schema_refs-0-url": schema_ref.url,
                "schema_refs-0-name": new_schema_ref_name,
                "readme_url": "https://example.com",
                "documentation_items-0-id": documentation_item.id,
                "documentation_items-0-name": new_documentation_item_name,
                "documentation_items-0-url": documentation_item.url,
                "documentation_items-TOTAL_FORMS": 1,
                "documentation_items-INITIAL_FORMS": 1,
                "schema_refs-TOTAL_FORMS": 1,
                "schema_refs-INITIAL_FORMS": 1,
                "implementations-TOTAL_FORMS": 0,
                "implementations-INITIAL_FORMS": 0,
            },
        )
    schema_ref.refresh_from_db()
    documentation_item.refresh_from_db()
    assert schema_ref.name == new_schema_ref_name
    assert documentation_item.name == new_documentation_item_name


@pytest.mark.django_db
def test_api_key_shown_to_user():
    user = UserFactory.create()
    client = Client()
    client.force_login(user)
    mock_api_key = "mock-api-key"
    with patch.object(Profile, "set_new_api_key") as mocked_set_new_api_key:
        mocked_set_new_api_key.return_value = mock_api_key
        response = client.post("/account/api-key/", follow=True)
        assert response.status_code == 200
        assert mock_api_key in str(response.content)


@pytest.mark.django_db
def test_api_key_can_be_deleted():
    user = UserFactory.create()
    api_key = APIKeyFactory.create(profile=user.profile)
    client = Client()
    client.force_login(user)
    get_response = client.get("/account/api-key/delete/")
    assert get_response.status_code == 200
    assert APIKey.objects.filter(pk=api_key.pk).exists()
    post_response = client.post("/account/api-key/delete/")
    assertRedirects(post_response, "/account/api-key/")
    assert not APIKey.objects.filter(pk=api_key.pk).exists()


@pytest.mark.django_db
def test_api_key_delete_404s_without_key():
    user = UserFactory.create()
    client = Client()
    client.force_login(user)
    assert client.get("/account/api-key/delete/").status_code == 404
    assert client.post("/account/api-key/delete/").status_code == 404


@pytest.mark.django_db
def test_api_key_can_be_replaced():
    user = UserFactory.create()
    api_key = APIKeyFactory.create(profile=user.profile)
    client = Client()
    client.force_login(user)
    get_response = client.get("/account/api-key/replace/")
    assert get_response.status_code == 200
    assert APIKey.objects.filter(pk=api_key.pk).exists()
    post_response = client.post("/account/api-key/")
    assert post_response.status_code == 200
    assert not APIKey.objects.filter(pk=api_key.pk).exists()
    new_api_key = post_response.context["new_api_key"]
    assert new_api_key in post_response.content.decode()


@pytest.mark.django_db
def test_api_key_replace_404s_without_key():
    user = UserFactory.create()
    client = Client()
    client.force_login(user)
    assert client.get("/account/api-key/replace/").status_code == 404
    assert client.post("/account/api-key/replace/").status_code == 404


@pytest.mark.django_db
@patch("core.models.time.sleep", return_value=None)
def test_schema_ref_detail_shows_error_when_content_fetch_fails(mock_sleep):
    client = Client()
    url = "https://example.com/definition.json"
    with requests_mock.Mocker() as m:
        m.get(url, exc=requests.exceptions.ConnectionError)
        schema_ref = SchemaRefFactory(url=url)
        response = client.get(
            f"/schemas/{schema_ref.schema.id}/definition/{schema_ref.id}",
            follow=True,
        )
    assert response.status_code == 200
    assert b"content-fetch-error" in response.content


@pytest.mark.django_db
def test_schema_ref_detail_renders_content_on_successful_fetch():
    client = Client()
    url = "http://example.com/schema.json"
    with requests_mock.Mocker() as m:
        m.get(url, text='{"type": "object"}')
        schema_ref = SchemaRefFactory(url=url)
        response = client.get(
            f"/schemas/{schema_ref.schema.id}/definition/{schema_ref.id}",
            follow=True,
        )
    assert response.status_code == 200
    assert b"content-fetch-error" not in response.content
    assert b"nohighlight" not in response.content
    assert b'<code class="language-json">' in response.content


@pytest.mark.django_db
def test_schema_ref_detail_skips_highlighting_when_content_too_large():
    client = Client()
    url = "https://example.com/huge.json"
    with requests_mock.Mocker() as m:
        m.get(url, text="x" * (MAX_HIGHLIGHTED_CONTENT_LENGTH + 1))
        schema_ref = SchemaRefFactory(url=url)
        response = client.get(
            f"/schemas/{schema_ref.schema.id}/definition/{schema_ref.id}",
            follow=True,
        )
    assert response.status_code == 200
    assert b'<code class="nohighlight">xxx' in response.content
    assert b"content-fetch-error" not in response.content


@pytest.mark.django_db
@patch("core.models.time.sleep", return_value=None)
def test_schema_detail_shows_error_when_readme_content_fetch_fails(mock_sleep):
    schema = SchemaFactory()
    client = Client()
    url = "https://example.com/README.md"
    with requests_mock.Mocker() as m:
        m.get(url, exc=requests.exceptions.ConnectionError)
        DocumentationItemFactory(
            schema=schema, role=DocumentationItem.DocumentationItemRole.README, url=url
        )
        response = client.get(f"/schemas/{schema.id}", follow=True)
    assert response.status_code == 200
    assert b"content-fetch-error" in response.content


@pytest.mark.django_db
def test_schema_detail_renders_readme_on_successful_fetch():
    schema = SchemaFactory()
    client = Client()
    url = "https://example.com/readme.txt"
    with requests_mock.Mocker() as m:
        m.get(url, text="Hello readme")
        DocumentationItemFactory(
            schema=schema,
            role=DocumentationItem.DocumentationItemRole.README,
            format=DocumentationItem.DocumentationItemFormat.PlainText,
            url=url,
        )
        response = client.get(f"/schemas/{schema.id}", follow=True)
    assert response.status_code == 200
    assert b"content-fetch-error" not in response.content
    assert b"Hello readme" in response.content


@pytest.mark.django_db
def test_schema_detail_renders_raw_html_markdown_readme():
    schema = SchemaFactory()
    url = "https://example.com/README.md"
    readme_text = (
        "<h1>What this repository is</h1>\n\n"
        '<p>See <a href="https://example.com/spec">the spec</a>.</p>\n'
    )
    with requests_mock.Mocker() as m:
        m.get(url, text=readme_text)
        DocumentationItemFactory(
            schema=schema,
            role=DocumentationItem.DocumentationItemRole.README,
            format=DocumentationItem.DocumentationItemFormat.Markdown,
            url=url,
        )
        response = Client().get(f"/schemas/{schema.id}")
    assert response.status_code == 200
    assert b"<h1>What this repository is</h1>" in response.content
    assert b'<a href="https://example.com/spec">the spec</a>' in response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "readme_format,readme_text",
    [
        (DocumentationItem.DocumentationItemFormat.Markdown, "<!-- nothing -->\n\n"),
        (DocumentationItem.DocumentationItemFormat.PlainText, "  \n\n"),
    ],
)
def test_schema_detail_links_to_empty_readme(readme_format, readme_text):
    schema = SchemaFactory()
    url = "https://example.com/README.md"
    with requests_mock.Mocker() as m:
        m.get(url, text=readme_text)
        DocumentationItemFactory(
            schema=schema,
            role=DocumentationItem.DocumentationItemRole.README,
            format=readme_format,
            url=url,
        )
        response = Client().get(f"/schemas/{schema.id}")
    assert response.status_code == 200
    assert b"schema-readme" not in response.content
    assert b"content-fetch-error" not in response.content
    assert b"View external README at" in response.content


def test_render_markdown_strips_disallowed_html():
    html = render_markdown(
        '<p onclick="x()">Hi</p><a href="javascript:alert(1)">bad</a>'
    )
    assert "<p>Hi</p>" in html
    assert "onclick" not in html
    assert "javascript:" not in html


@pytest.mark.django_db
@pytest.mark.parametrize("readme_format", [None, ""])
def test_schema_detail_links_to_readme_without_renderable_format(readme_format, caplog):
    schema = SchemaFactory()
    url = "https://example.com/README.md"
    DocumentationItemFactory(
        schema=schema,
        role=DocumentationItem.DocumentationItemRole.README,
        format=readme_format,
        url=url,
    )
    with requests_mock.Mocker() as m, caplog.at_level(logging.ERROR):
        response = Client().get(f"/schemas/{schema.id}")
    assert response.status_code == 200
    assert not m.called
    assert not caplog.records
    assert b"content-fetch-error" not in response.content
    assert url.encode() in response.content


@pytest.mark.django_db
def test_schema_export_sends_manifest():
    schema = SchemaFactory()
    SchemaRefFactory(schema=schema)
    DocumentationItemFactory(schema=schema)
    ImplementationFactory(schema=schema)
    client = Client()
    response = client.get(f"/schemas/{schema.id}/export")
    assert response.status_code == 200
    manifest = json.loads(response.content)
    assert_schema_matches_manifest(schema, manifest)


def _upload_manifest_file(content):
    return SimpleUploadedFile("manifest.json", content, content_type="application/json")


def test_upload_manifest_requires_login():
    response = Client().get("/manage/schema/new/manifest")
    assert response.status_code == 302
    assert response["Location"].startswith(settings.LOGIN_URL)


@pytest.mark.django_db
def test_upload_manifest_creates_schema():
    user = UserFactory()
    client = Client()
    client.force_login(user)
    manifest = {
        "name": "Mock schema",
        "description": "A test schema that is definitely real",
        "documents": {
            "https://example.com/definition.json": {
                "type": "definition",
                "name": "Mock definition",
            },
            "https://example.com/readme.md": {
                "type": "documentation",
                "name": "README.md",
                "role": "readme",
                "format": "markdown",
            },
            "https://example.com/implementation": {
                "type": "implementation",
                "isOpenSource": True,
            },
        },
    }
    response = client.post(
        "/manage/schema/new/manifest",
        {"manifest_file": _upload_manifest_file(json.dumps(manifest).encode())},
    )

    schema = Schema.objects.get(created_by=user)
    assertRedirects(response, f"/schemas/{schema.id}")
    assert_schema_matches_manifest(schema, manifest)


@pytest.mark.django_db
def test_upload_manifest_ignores_public_value():
    user = UserFactory()
    client = Client()
    client.force_login(user)
    manifest = {
        "name": "Mock schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    client.post(
        "/manage/schema/new/manifest",
        {"manifest_file": _upload_manifest_file(json.dumps(manifest).encode())},
    )

    schema = Schema.objects.get(created_by=user)
    assert schema.published_at is None
    assert_schema_matches_manifest(schema, manifest | {"public": False})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "content, expected_error",
    [
        (b"not json", "Undecodable JSON: Expecting value"),
        (b'{"name": "\xff"}', "The uploaded file must be UTF-8 encoded JSON"),
        (
            b'{"not_a_manifest": true}',
            "Incorrect manifest format: 'name' is a required property",
        ),
        (
            b'{"name": 123, "documents": {}}',
            "Incorrect manifest format: 123 is not of type 'string' (at $.name)",
        ),
    ],
)
def test_upload_manifest_rejects_invalid_files(content, expected_error):
    client = Client()
    client.force_login(UserFactory())
    response = client.post(
        "/manage/schema/new/manifest",
        {"manifest_file": _upload_manifest_file(content)},
    )

    assert response.status_code == 200
    assert response.context["form"].errors["manifest_file"] == [expected_error]
    assert not Schema.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "manifest, expected_ending",
    [
        (list(range(10000)), " is not of type 'object'"),
        (
            {
                "name": "Mock schema",
                "documents": {
                    f"https://example.com/implementation/{i}": {
                        "type": "implementation"
                    }
                    for i in range(1000)
                },
            },
            " should not be valid under {'description': 'Ensure at least one property value is a definition', 'additionalProperties': {'not': {'$ref': '#/$defs/definition'}}} (at $.documents)",
        ),
        (
            {
                "name": ["y" * 2000],
                "documents": {
                    "https://example.com/definition.json": {"type": "definition"}
                },
            },
            "['yyyyyyyyyyyy...yyyyyyyyyyyyy'] is not of type 'string' (at $.name)",
        ),
    ],
)
def test_upload_manifest_trims_long_validation_errors(manifest, expected_ending):
    client = Client()
    client.force_login(UserFactory())
    response = client.post(
        "/manage/schema/new/manifest",
        {"manifest_file": _upload_manifest_file(json.dumps(manifest).encode())},
    )

    [error] = response.context["form"].errors["manifest_file"]
    assert len(error) < 500
    assert "..." in error
    assert error.endswith(expected_ending)


@pytest.mark.django_db
def test_upload_manifest_requires_a_file():
    client = Client()
    client.force_login(UserFactory())
    response = client.post("/manage/schema/new/manifest", {})

    assert response.status_code == 200
    assert "manifest_file" in response.context["form"].errors
    assert not Schema.objects.exists()


@pytest.mark.django_db
def test_upload_manifest_rejects_large_files(settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 100
    client = Client()
    client.force_login(UserFactory())
    manifest = {
        "name": "A" * 200,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        "/manage/schema/new/manifest",
        {"manifest_file": _upload_manifest_file(json.dumps(manifest).encode())},
    )

    assert response.status_code == 200
    assert response.context["form"].errors["manifest_file"] == [
        "Manifest files must be 100\xa0bytes or smaller"
    ]
    assert not Schema.objects.exists()


@pytest.mark.django_db
def test_replace_manifest_404s_for_other_users_schemas():
    schema = SchemaFactory()
    client = Client()
    client.force_login(UserFactory())
    response = client.get(f"/manage/schema/{schema.id}/manifest")
    assert response.status_code == 404


@pytest.mark.django_db
def test_replace_manifest_keeps_private_schemas_private():
    schema = SchemaFactory(published_at=None)
    SchemaRefFactory(schema=schema, url="https://example.com/old.json")
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            "manifest_text": json.dumps(schema.to_manifest(), indent=4),
        },
    )

    assertRedirects(response, f"/schemas/{schema.id}")
    schema.refresh_from_db()
    assert_schema_matches_manifest(schema, manifest | {"public": False})


@pytest.mark.django_db
def test_replace_manifest_updates_public_schemas():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            "manifest_text": json.dumps(schema.to_manifest(), indent=4),
        },
    )

    assertRedirects(response, f"/schemas/{schema.id}")
    schema.refresh_from_db()
    assert_schema_matches_manifest(schema, manifest)


@pytest.mark.django_db
def test_replace_manifest_prevents_unpublishing_schemas():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            "manifest_text": json.dumps(schema.to_manifest(), indent=4),
        },
    )

    assert response.status_code == 200
    [error] = response.context["form"].errors["manifest_file"]
    assert "Public schemas cannot be made private" in error
    # The page shouldn't display the rejected manifest's values
    assert response.context["schema"].name != "Replacement schema"
    schema.refresh_from_db()
    assert schema.name != "Replacement schema"
    assert schema.published_at is not None


@pytest.mark.django_db
def test_replace_manifest_prevents_published_conflicts():
    schema = SchemaFactory()
    url = "https://example.com/definition.json"
    SchemaRefFactory(schema=SchemaFactory(), url=url)
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "public": True,
        "documents": {url: {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            "manifest_text": json.dumps(schema.to_manifest(), indent=4),
        },
    )

    assert response.status_code == 200
    [error] = response.context["form"].errors["manifest_file"]
    assert "is already using this schema's URL" in error
    schema.refresh_from_db()
    assert schema.name != "Replacement schema"
    assert not schema.schemaref_set.filter(url=url).exists()


@pytest.mark.django_db
def test_replace_manifest_shows_formatted_current_manifest():
    schema = SchemaFactory()
    SchemaRefFactory(schema=schema)
    client = Client()
    client.force_login(schema.created_by)
    response = client.get(f"/manage/schema/{schema.id}/manifest")

    assert response.context["form"]["manifest_text"].value() == json.dumps(
        schema.to_manifest(), indent=4
    )


@pytest.mark.django_db
def test_upload_manifest_has_no_text_editor_for_new_schemas():
    client = Client()
    client.force_login(UserFactory())
    response = client.get("/manage/schema/new/manifest")

    assert "manifest_text" not in response.context["form"].fields


@pytest.mark.django_db
def test_replace_manifest_from_edited_text():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Edited schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {"manifest_text": json.dumps(manifest)},
    )

    assertRedirects(response, f"/schemas/{schema.id}")
    schema.refresh_from_db()
    assert_schema_matches_manifest(schema, manifest)


@pytest.mark.django_db
def test_replace_manifest_rejects_invalid_edited_text():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    response = client.post(
        f"/manage/schema/{schema.id}/manifest", {"manifest_text": "{not json"}
    )

    assert response.status_code == 200
    [error] = response.context["form"].errors["manifest_text"]
    assert error.startswith("Undecodable JSON")


@pytest.mark.django_db
def test_replace_manifest_rejects_file_and_edited_text():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            "manifest_text": json.dumps(schema.to_manifest() | {"name": "Edited"}),
        },
    )

    assert response.status_code == 200
    assert response.context["form"].non_field_errors()
    schema.refresh_from_db()
    assert schema.name not in ("Replacement schema", "Edited")


@pytest.mark.django_db
def test_replace_manifest_ignores_reformatted_unedited_text():
    schema = SchemaFactory()
    client = Client()
    client.force_login(schema.created_by)
    manifest = {
        "name": "Replacement schema",
        "public": True,
        "documents": {"https://example.com/definition.json": {"type": "definition"}},
    }
    response = client.post(
        f"/manage/schema/{schema.id}/manifest",
        {
            "manifest_file": _upload_manifest_file(json.dumps(manifest).encode()),
            # Same content as the initial value, but compact and with keys reordered
            "manifest_text": json.dumps(schema.to_manifest(), sort_keys=True),
        },
    )

    assertRedirects(response, f"/schemas/{schema.id}")
    schema.refresh_from_db()
    assert_schema_matches_manifest(schema, manifest)


@pytest.mark.django_db
def test_homepage_search_is_stemmed():
    schema = SchemaFactory(name="Invoice Schema")
    SchemaRefFactory(schema=schema)
    response = Client().get("/?search_query=Schemas")
    assert schema.name in str(response.content)


@pytest.mark.django_db
def test_homepage_no_query_lists_alphabetically():
    last_schema = SchemaFactory(name="ZZZ Last Schema")
    SchemaRefFactory(schema=last_schema)
    first_schema = SchemaFactory(name="AAA First Schema")
    SchemaRefFactory(schema=first_schema)
    names = [s.name for s in Client().get("/").context["schemas"]]
    assert names == ["AAA First Schema", "ZZZ Last Schema"]


@pytest.mark.django_db
def test_homepage_search_matches_id_value():
    mock_definition_url = "http://example.com/definition.json"
    with requests_mock.Mocker() as m:
        m.get(mock_definition_url, text=f'{{"$id": "{mock_definition_url}"}}')
        schemaRef = SchemaRefFactory(url=mock_definition_url)

    response = Client().get(f"/?search_query={mock_definition_url.upper()}")
    assert schemaRef.schema.name in str(response.content)


@pytest.mark.django_db
def test_homepage_id_value_miss_falls_back_to_search():
    search_query = "http://example.com/definition.json"
    schema = SchemaFactory(description=f"This description includes {search_query}")
    SchemaRefFactory(schema=schema)
    response = Client().get(f"/?search_query={search_query}")
    assert schema.name in str(response.content)


@pytest.mark.django_db
def test_homepage_id_value_miss_is_logged(caplog):
    search_query = "http://example.com/definition.json"
    with caplog.at_level(logging.INFO):
        Client().get(f"/?search_query={search_query}")
    search_logs = [r.json_fields for r in caplog.records if hasattr(r, "json_fields")]
    assert search_logs == [
        {
            "event": "search",
            "source": "homepage",
            "query": search_query,
            "query_type": "id_value",
            "is_hit": False,
            "result_count": 0,
            "specification_file_type": None,
            "documentation_role": None,
        }
    ]


@pytest.mark.django_db
def test_homepage_id_value_match_is_not_logged_as_miss(caplog):
    mock_definition_url = "http://example.com/definition.json"
    with requests_mock.Mocker() as m:
        m.get(mock_definition_url, text=f'{{"$id": "{mock_definition_url}"}}')
        SchemaRefFactory(url=mock_definition_url)

    with caplog.at_level(logging.INFO):
        Client().get(f"/?search_query={mock_definition_url}")
    search_logs = [r.json_fields for r in caplog.records if hasattr(r, "json_fields")]
    assert len(search_logs) == 1
    assert search_logs[0]["is_hit"] is True
    assert search_logs[0]["result_count"] == 1


def test_oauth_authorize_sends_anonymous_users_to_the_allauth_login():
    response = Client().get("/oauth/authorize/")
    assert response.status_code == 302
    assert response["Location"].startswith(settings.LOGIN_URL)


@pytest.mark.django_db
def test_signup_page_renders():
    response = Client().get("/account/signup/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_site_name_defaults_to_plain_text():
    schema = SchemaFactory()
    client = Client()
    response = client.get(f"/schemas/{schema.id}")
    content = response.content.decode()
    assert f"{schema.name} - schemaindex" in content
    assert 'Schemas<span class="text--logo">.</span>Pub' not in content


@pytest.mark.django_db
def test_schemas_pub_site_name_renders_logo(settings):
    settings.SITE_NAME = "Schemas.Pub"
    schema = SchemaFactory()
    client = Client()
    response = client.get(f"/schemas/{schema.id}")
    content = response.content.decode()
    assert f"{schema.name} - Schemas.Pub" in content
    assert 'Schemas<span class="text--logo">.</span>Pub' in content
