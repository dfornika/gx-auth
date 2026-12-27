"""URLs for the admin-hosted OpenFGA inspector and the project management pages.

Included from `config/urls.py` *before* `admin.site.urls` — the admin's
`catch_all_view` matches every unclaimed `admin/*` path, so anything mounted
after it is unreachable.
"""

from django.contrib import admin
from django.urls import path

from registry import admin_views as manage_views

from . import admin_views

app_name = "fga_inspector"

urlpatterns = [
    path(
        "tuples/",
        admin.site.admin_view(admin_views.TupleBrowserView.as_view()),
        name="tuples",
    ),
    path(
        "expand/",
        admin.site.admin_view(admin_views.ExpandView.as_view()),
        name="expand",
    ),
    path(
        "tree/",
        admin.site.admin_view(admin_views.ProjectTreeView.as_view()),
        name="tree",
    ),
    path(
        "orphans/",
        admin.site.admin_view(admin_views.OrphanedTuplesView.as_view()),
        name="orphans",
    ),
    # Project management (registry.admin_views): the only admin pages that change anything.
    path(
        "projects/new/",
        admin.site.admin_view(manage_views.ProjectCreateView.as_view()),
        name="project_new",
    ),
    path(
        "projects/<str:project_id>/",
        admin.site.admin_view(manage_views.ProjectManageView.as_view()),
        name="project",
    ),
]
