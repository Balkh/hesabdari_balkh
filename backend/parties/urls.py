from django.urls import path

from .views import party_active, party_collection, party_detail

urlpatterns = [
    path("", party_collection, name="party-collection"),
    path("<int:pk>/", party_detail, name="party-detail"),
    path("<int:pk>/active/", party_active, name="party-active"),
]
