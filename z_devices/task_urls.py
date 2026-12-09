"""`/api/tasks/` (BE-02 v1.7, contract tasks 7): owner Token, Device (a PC with a member) or Member session (T·D·M)."""
from django.urls import path

from . import views_tasks

app_name = "z_tasks"

urlpatterns = [
    path("", views_tasks.TasksView.as_view(), name="tasks"),
    path("<int:task_id>/", views_tasks.TaskView.as_view(), name="task"),
    path("<int:task_id>/action/", views_tasks.TaskActionV2View.as_view(), name="task-action"),
    path("<int:task_id>/place/", views_tasks.TaskPlaceView.as_view(), name="task-place"),
    path("<int:task_id>/attachments/", views_tasks.TaskAttachmentsView.as_view(), name="task-attachments"),
    path("<int:task_id>/attachments/<uuid:file_id>/", views_tasks.TaskAttachmentView.as_view(), name="task-attachment"),
    path("<int:task_id>/chat/", views_tasks.TaskChatV2View.as_view(), name="task-chat"),
    path("<int:task_id>/chat/read/", views_tasks.TaskChatReadV2View.as_view(), name="task-chat-read"),
]
