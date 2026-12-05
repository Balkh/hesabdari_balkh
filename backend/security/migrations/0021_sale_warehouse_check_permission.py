"""Install the independent permission used by the scoped sale warehouse queue."""
from django.db import migrations


def seed_warehouse_check_permission(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    permission, _ = permissions.get_or_create(key="sales.warehousecheck.issue", defaults={
        "domain": "sales", "resource": "warehousecheck", "action": "issue", "is_sensitive": False,
        "description": "Issue a warehouse check for an allocated posted sale in the assigned warehouse",
    })
    grants.get_or_create(role=roles.get(code="GM"), permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0020_enable_gm_sale_approval")]
    operations = [migrations.RunPython(seed_warehouse_check_permission, migrations.RunPython.noop)]
