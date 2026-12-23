from django.urls import include, path

from z_apps import views as app_views
from z_apps import views_share as share_views

from . import views, views_rules

app_name = "z_devices"

urlpatterns = [
    path("", views.DeviceListView.as_view(), name="list"),
    path("enroll/", views.EnrollView.as_view(), name="enroll"),
    path("heartbeat/", views.HeartbeatView.as_view(), name="heartbeat"),
    path("enrollment-key/", views.EnrollmentKeyView.as_view(), name="enrollment-key"),
    path(
        "enrollment-key/rotate/",
        views.EnrollmentKeyRotateView.as_view(),
        name="enrollment-key-rotate",
    ),
    path("members/", views.MemberListCreateView.as_view(), name="members"),
    path("members/tags/", views.MemberTagsView.as_view(), name="member-tags"),
    # v2.0 PLAN-04 (specs/v20.md V13): email the Zinwe app link to the team. Before members/<id>/.
    path("members/app-invite/", share_views.OwnerAppInviteView.as_view(), name="member-app-invite"),
    # v2.0 APP-09 / WA-01 (specs/v20.md V9): the owner's share-in targets (Business app).
    path("share/targets/", share_views.OwnerShareTargetsView.as_view(), name="share-targets"),
    path("members/<int:member_id>/", views.MemberDetailView.as_view(), name="member-detail"),
    # FR-44 team pictures: the owner sets any of their members'; a PC sets its own member's; a signed URL serves it.
    path("members/<int:member_id>/picture/", views.MemberPictureView.as_view(), name="member-picture"),
    path("me/picture/", views.DevicePictureView.as_view(), name="device-picture"),
    path("pictures/<str:token>.jpg", views.PictureFileView.as_view(), name="picture"),
    path(
        "members/<int:member_id>/rotate-id/",
        views.MemberRotateIdView.as_view(),
        name="member-rotate-id",
    ),
    path("members/<int:member_id>/rotate/", views.MemberRotateIdView.as_view(), name="member-rotate"),
    path("<int:device_id>/usb/restore/", views.DeviceUsbRestoreView.as_view(), name="device-usb-restore"),
    path(
        "members/<int:member_id>/deactivate/",
        views.MemberDeactivateView.as_view(),
        name="member-deactivate",
    ),
    path(
        "members/<int:member_id>/message/",
        views.MemberMessageView.as_view(),
        name="member-message",
    ),
    path(
        "members/<int:member_id>/messages/",
        views.MemberThreadView.as_view(),
        name="member-thread",
    ),
    path(
        "members/<int:member_id>/tasks/",
        views.MemberTaskCreateView.as_view(),
        name="member-tasks",
    ),
    path("members/<int:member_id>/todos/", views.MemberTodosView.as_view(), name="member-todos"),
    # v1.7 BE-03 (core §4.3): the member's signed-in phones and browsers, and signing them out.
    path("members/<int:member_id>/sessions/", app_views.OwnerMemberSessionsView.as_view(),
         name="member-sessions"),
    path("members/<int:member_id>/sessions/sign-out-all/", app_views.OwnerMemberSignOutAllView.as_view(),
         name="member-sessions-sign-out-all"),
    path("members/<int:member_id>/sessions/<uuid:session_id>/", app_views.OwnerMemberSessionView.as_view(),
         name="member-session"),
    path("todos/", views.TodoListView.as_view(), name="todos"),
    path("todos/<str:client_id>/", views.DeviceTodoView.as_view(), name="todo-detail"),
    path("tasks/", views.TaskListView.as_view(), name="tasks"),
    path("tasks/<int:task_id>/", views.TaskDetailView.as_view(), name="task-detail"),
    path("tasks/<int:task_id>/action/", views.TaskActionView.as_view(), name="task-action"),
    path("tasks/<int:task_id>/chat/", views.TaskChatView.as_view(), name="task-chat"),
    path("tasks/<int:task_id>/chat/read/", views.TaskChatReadView.as_view(), name="task-chat-read"),
    # v1.4 team chat from the Zinwe window (z_chat).
    path("chat/", include("z_chat.device_urls")),
    # v1.4 rules: work hours by scope, holidays, leave.
    path("rules/hours/", views_rules.RulesHoursView.as_view(), name="rules-hours"),
    path("rules/scopes/", views_rules.RulesScopesView.as_view(), name="rules-scopes"),
    path("rules/holidays/", views_rules.HolidaysView.as_view(), name="rules-holidays"),
    path("rules/holidays/<int:holiday_id>/", views_rules.HolidayDetailView.as_view(), name="rules-holiday"),
    path("leave/", views_rules.LeaveView.as_view(), name="leave"),
    path("leave/<int:leave_id>/decision/", views_rules.LeaveDecisionView.as_view(), name="leave-decision"),
    path("messages/", views.DeviceMessagesView.as_view(), name="messages"),
    path("messages/read/", views.DeviceMessagesReadView.as_view(), name="messages-read"),
    path("feedback/", views.DeviceFeedbackView.as_view(), name="feedback"),
    path("issues/", views.DeviceIssueView.as_view(), name="issues"),
    path("notifications/", views.OwnerFeedView.as_view(), name="owner-feed"),
    path("notifications/settings/", views.NotificationPrefsView.as_view(), name="notification-prefs"),
    path("notifications/push/", views.PushStatusView.as_view(), name="push-status"),
    path("notifications/push/subscribe/", views.PushSubscribeView.as_view(), name="push-subscribe"),
    path("notifications/push/unsubscribe/", views.PushUnsubscribeView.as_view(), name="push-unsubscribe"),
    path("releases/<int:pk>/download/", views.DeviceReleaseDownloadView.as_view(), name="release-download"),
    path("policy/", views.PolicyView.as_view(), name="policy"),
    path("policy/current/", views.CurrentPolicyView.as_view(), name="policy-current"),
    path("policy/blocklist/", views.DeviceBlockSetView.as_view(), name="policy-blocklist"),
    path("lists/", views.BlockListsView.as_view(), name="block-lists"),
    path("lists/<str:key>/sites/", views.BlockListSitesView.as_view(), name="block-list-sites"),
    path("events/", views.EventFeedView.as_view(), name="events"),
    path("events/upload/", views.EventUploadView.as_view(), name="events-upload"),
    path("events/counts/", views.EventCountsView.as_view(), name="event-counts"),
    path("events/<int:event_id>/email/", views.EventEmailView.as_view(), name="event-email"),
    path("events/<int:event_id>/handled/", views.EventHandledView.as_view(), name="event-handled"),
    path("work-log/", views.WorkLogView.as_view(), name="work-log"),
    path("reports/", views.ReportView.as_view(), name="reports"),
    path("reports/download/", views.ReportDownloadView.as_view(), name="reports-download"),
    path("reports/send/", views.ReportSendView.as_view(), name="reports-send"),
    path("reports/schedules/", views.ReportScheduleListView.as_view(), name="report-schedules"),
    path("reports/schedules/<int:schedule_id>/", views.ReportScheduleDetailView.as_view(), name="report-schedule"),
    path(
        "reports/schedules/<int:schedule_id>/send-now/",
        views.ReportScheduleSendNowView.as_view(),
        name="report-schedule-send-now",
    ),
    path("reports/deliveries/", views.ReportDeliveryListView.as_view(), name="report-deliveries"),
    path("work-log/<int:log_id>/decision/", views.BreakDecisionView.as_view(), name="break-decision"),
    path("metrics/", views.MetricsFeedView.as_view(), name="metrics"),
    path("metrics/top/", views.MetricsTopView.as_view(), name="metrics-top"),
    path("metrics/upload/", views.MetricUploadView.as_view(), name="metrics-upload"),
]
