from django.urls import path

from inward.web import views, views_exceptions

app_name = "web"
urlpatterns = [
    path("", views.home, name="home"),
    path("imports/preview/", views.import_preview, name="import_preview"),
    path("system/health/", views.health, name="health"),
    path("system/exceptions/", views_exceptions.exceptions, name="exceptions"),
    path("system/exceptions/<int:pk>/resolve/", views_exceptions.resolve, name="exception_resolve"),
    path("healthz", views.healthz, name="healthz"),
]
