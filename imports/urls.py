from django.urls import path

from . import views

urlpatterns = [
    path(
        "clinics/<str:clinic_id>/clients/bulk",
        views.bulk_clients,
        name="bulk-clients",
    ),
    path(
        "clinics/<str:clinic_id>/patients/bulk",
        views.bulk_patients,
        name="bulk-patients",
    ),
]
