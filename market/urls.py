from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("profile/", views.profile_page, name="profile"),
    path("admin-monitor/", views.admin_monitor, name="admin_monitor"),
]
