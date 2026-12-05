"""Grant the existing commercial sale approval capability to the GM role."""
from django.db import migrations


def enable_gm_sale_approval(apps, schema_editor):
    alias = schema_editor.connection.alias
    Role = apps.get_model("security", "Role")
    Permission = apps.get_model("security", "Permission")
    RolePermission = apps.get_model("security", "RolePermission")
    RolePermission.objects.using(alias).get_or_create(
        role=Role.objects.using(alias).get(code="GM"),
        permission=Permission.objects.using(alias).get(key="sales.document.approve"),
    )


def remove_gm_sale_approval(apps, schema_editor):
    RolePermission = apps.get_model("security", "RolePermission")
    RolePermission.objects.using(schema_editor.connection.alias).filter(
        role__code="GM", permission__key="sales.document.approve",
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("security", "0019_sale_review_permissions")]
    operations = [migrations.RunPython(enable_gm_sale_approval, remove_gm_sale_approval)]
