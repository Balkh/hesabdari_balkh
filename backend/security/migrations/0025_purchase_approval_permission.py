"""Install the commercial purchase approval permission on existing databases."""
from django.db import migrations


def seed_purchase_approval_permission(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    permission, _ = permissions.get_or_create(key="purchases.document.approve", defaults={
        "domain": "purchases", "resource": "document", "action": "approve", "is_sensitive": False,
        "description": "GM commercially approves a submitted purchase version and its supplier invoice",
    })
    grants.get_or_create(role=roles.get(code="GM"), permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0024_purchase_review_permissions")]
    operations = [migrations.RunPython(seed_purchase_approval_permission, migrations.RunPython.noop)]
