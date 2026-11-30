from django.urls import path
from .views import product_collection, product_detail, product_active

urlpatterns = [
    path("", product_collection, name="product-collection"),
    path("<int:pk>/", product_detail, name="product-detail"),
    path("<int:pk>/active/", product_active, name="product-active"),
]
