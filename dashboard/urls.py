from django.urls import path

from . import views

app_name = "dashboard"

urlpatterns = [
    path("", views.overview, name="overview"),
    path("applications/", views.applications, name="applications"),
    path("application/<int:pk>/", views.application_detail, name="application_detail"),
    path("deliverable/<int:pk>/",views.deliverable_detail,name="deliverable_detail"),
    path("deliverable-attachment/<int:pk>/delete/",views.delete_deliverable_attachment,name="delete_deliverable_attachment"),
    path("export/", views.export_applications, name="export_applications"),
]
