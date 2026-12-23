"""Member team chat (member-api C1–C10, v1.7), mounted at /api/member/chat/: the routes of `device_urls.py` for a
member session (phone, member web). C11 report is v2.0 and not opened yet."""
from django.urls import path

from . import member_views as views

urlpatterns = [
    path("", views.MemberConversationsView.as_view(), name="member-chat"),
    path("direct/", views.MemberDirectView.as_view(), name="member-chat-direct"),
    path("people/", views.MemberPeopleView.as_view(), name="member-chat-people"),
    path("<int:conversation_id>/", views.MemberConversationView.as_view(), name="member-chat-conversation"),
    path("<int:conversation_id>/messages/", views.MemberMessagesView.as_view(), name="member-chat-messages"),
    path("<int:conversation_id>/messages/<int:line_id>/", views.MemberMessageView.as_view(),
         name="member-chat-message"),
    path("<int:conversation_id>/read/", views.MemberReadView.as_view(), name="member-chat-read"),
]
