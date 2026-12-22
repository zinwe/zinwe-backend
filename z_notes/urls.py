"""`/api/notes/` (specs/v19.md §3.4, §4.5). Ink and file routes come with BD4 / BD5a."""
from django.urls import path

from . import views

urlpatterns = [
    path("", views.NotesView.as_view(), name="notes"),
    path("<int:note_id>/", views.NoteView.as_view(), name="note"),
    path("<int:note_id>/items/<int:item_id>/", views.NoteItemView.as_view(), name="note-item"),
    path("<int:note_id>/state/", views.NoteStateView.as_view(), name="note-state"),
    path("<int:note_id>/secret/", views.SecretView.as_view(), name="note-secret"),
    path("<int:note_id>/secret/reveal/", views.SecretRevealView.as_view(), name="note-secret-reveal"),
    path("<int:note_id>/secret/log/", views.SecretLogView.as_view(), name="note-secret-log"),
]
