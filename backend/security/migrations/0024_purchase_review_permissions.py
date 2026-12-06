"""Seed the independent ordinary purchase review permissions for the GM."""
from django.db import migrations


def seed_purchase_review_permissions(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    gm = roles.get(code="GM")
    for action, description, sensitive in (
        ("assign_review", "GM assigns a reviewer for a submitted purchase version", True),
        ("review", "Read submitted purchase versions assigned to this reviewer", False),
    ):
        permission, _ = permissions.get_or_create(key=f"purchases.document.{action}", defaults={
            "domain": "purchases", "resource": "document", "action": action,
            "description": description, "is_sensitive": sensitive,
        })
        grants.get_or_create(role=gm, permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0023_purchase_submission_permission")]
    operations = [migrations.RunPython(seed_purchase_review_permissions, migrations.RunPython.noop)]
