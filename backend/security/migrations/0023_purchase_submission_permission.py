"""Install the permission to submit ordinary purchase drafts for review."""
from django.db import migrations


def seed_purchase_submission_permission(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    permission, _ = permissions.get_or_create(key="purchases.document.submit", defaults={
        "domain": "purchases", "resource": "document", "action": "submit", "is_sensitive": False,
        "description": "Submit an ordinary purchase draft version for review",
    })
    for role in roles.filter(code__in=("GM", "ACCOUNTANT")):
        grants.get_or_create(role=role, permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0022_sale_warehouse_handover_permission")]
    operations = [migrations.RunPython(seed_purchase_submission_permission, migrations.RunPython.noop)]
