"""Read-only admin pages for the registry's tables.

Changes go through the registry's services (audited, then written to the
engine), never through ModelAdmin forms, so nothing here adds or edits rows.
The management pages in `registry.admin_views` call those services; the
project list links to them.
"""

from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin

from .models import AliasRoot, Project, ProjectAlias, RegistryAudit


class _ReadOnly(ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AliasRoot)
class AliasRootAdmin(_ReadOnly):
    list_display = ("name", "description", "created_by", "created_at")
    search_fields = ("name",)


@admin.register(Project)
class ProjectAdmin(_ReadOnly):
    list_display = ("alias", "name", "state", "kind", "parent", "id", "created_at", "manage")
    list_filter = ("state", "kind", "root")
    search_fields = ("alias", "name", "id")

    @admin.display(description="")
    def manage(self, obj):
        url = reverse("fga_inspector:project", args=[obj.pk])
        return format_html('<a href="{}">Manage roles and state</a>', url)


@admin.register(ProjectAlias)
class ProjectAliasAdmin(_ReadOnly):
    list_display = ("alias", "project", "created_at")
    search_fields = ("alias", "project__id")


@admin.register(RegistryAudit)
class RegistryAuditAdmin(_ReadOnly):
    list_display = (
        "created_at",
        "action",
        "project",
        "performed_by",
        "on_behalf_of",
        "status",
    )
    list_filter = ("action", "status")
    search_fields = ("project__alias", "project__id", "on_behalf_of")
