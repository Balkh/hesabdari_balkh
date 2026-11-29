from django.urls import path

from .views import party_collection

urlpatterns = [path("", party_collection, name="party-collection")]
