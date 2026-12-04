"""Install the two independent sales review permissions on existing databases."""
from django.db import migrations

from security.permissions_catalog import CATALOG_BY_KEY


def seed_sale_review_permissions(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    gm = roles.get(code="GM")
    for key in ("sales.document.assign_review", "sales.document.review"):
        entry = CATALOG_BY_KEY[key]
        permission, _ = permissions.get_or_create(key=key, defaults={
            field: entry[field] for field in ("domain", "resource", "action", "description", "is_sensitive")
        })
        grants.get_or_create(role=gm, permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0018_audit_extended_guards")]
    operations = [migrations.RunPython(seed_sale_review_permissions, migrations.RunPython.noop)]
