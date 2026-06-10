from django.urls import path
from . import views

urlpatterns = [
    path('',        views.dashboard,     name='analytics_dashboard'),
    path('refresh/',views.refresh_cache, name='analytics_refresh'),
    path('api/',    views.api_stats,     name='analytics_api'),
]
