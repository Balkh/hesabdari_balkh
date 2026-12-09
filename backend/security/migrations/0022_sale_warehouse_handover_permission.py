"""Install the GM permission for physical warehouse handover confirmation."""
from django.db import migrations


def seed_handover_permission(apps, schema_editor):
    alias = schema_editor.connection.alias
    roles = apps.get_model("security", "Role").objects.using(alias)
    permissions = apps.get_model("security", "Permission").objects.using(alias)
    grants = apps.get_model("security", "RolePermission").objects.using(alias)
    permission, _ = permissions.get_or_create(key="sales.warehousecheck.confirm_handover", defaults={
        "domain": "sales", "resource": "warehousecheck", "action": "confirm_handover", "is_sensitive": True,
        "description": "GM confirms physical handover of a posted sale warehouse check",
    })
    grants.get_or_create(role=roles.get(code="GM"), permission=permission)


class Migration(migrations.Migration):
    dependencies = [("security", "0021_sale_warehouse_check_permission")]
    operations = [migrations.RunPython(seed_handover_permission, migrations.RunPython.noop)]
