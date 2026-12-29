from django.urls import path
from apps.notifications import views

app_name = "notifications"

urlpatterns = [
    path("", views.NotificationListView.as_view(), name="notification_list"),
    path("manual-actions/", views.ManualActionListView.as_view(), name="manual_action_list"),
    path("manual-actions/<uuid:action_id>/", views.ManualActionDetailView.as_view(), name="manual_action_detail"),
    path("manual-actions/<uuid:action_id>/resolve/", views.ManualActionResolveView.as_view(), name="manual_action_resolve"),
    path("manual-actions/<uuid:action_id>/retry/", views.ManualActionRetryView.as_view(), name="manual_action_retry"),
    path("<uuid:notification_id>/", views.NotificationDetailView.as_view(), name="notification_detail"),
    path("templates/", views.NotificationTemplateListView.as_view(), name="template_list"),
    path("templates/create/", views.NotificationTemplateCreateView.as_view(), name="template_create"),
    path("templates/<uuid:template_id>/edit/", views.NotificationTemplateUpdateView.as_view(), name="template_edit"),
    path("templates/<uuid:template_id>/toggle/", views.NotificationTemplateToggleActiveView.as_view(), name="template_toggle_active"),
    path("templates/preview/", views.NotificationTemplatePreviewApiView.as_view(), name="template_preview"),
    path("webhooks/arkesel/", views.ArkeselWebhookView.as_view(), name="arkesel_webhook"),
]
