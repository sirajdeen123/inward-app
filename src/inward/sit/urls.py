from django.urls import path

from inward.sit import views

app_name = "sit"
urlpatterns = [
    path("", views.sit_home, name="home"),
    path("fetch/", views.sit_fetch, name="fetch"),
    path("upload/", views.sit_upload, name="upload"),
    path("ships/", views.ship_list, name="ships"),
    path("ships/pre-go-live/", views.mark_pre_go_live, name="mark_pre_go_live"),
    path("left-out/", views.left_out, name="left_out"),
    path("left-out/pre-go-live/", views.pre_go_live_settle, name="pre_go_live_settle"),
    path("left-out/<str:ship_id>/bring-back/", views.bring_back, name="bring_back"),
    path("paper/", views.paper_list, name="paper"),
    path("paper/<int:pk>/legs/", views.paper_legs, name="paper_legs"),
    path("paper/evidence/<uuid:doc_pk>/", views.paper_evidence, name="paper_evidence"),
    path("ships/<str:ship_id>/paper/", views.paper_request, name="paper_request"),
    path("ships/<str:ship_id>/late/", views.late_ship, name="late_ship"),
    path("ships/<str:ship_id>/", views.ship_detail, name="ship"),
    path("imports/", views.import_list, name="imports"),
    path("imports/<int:pk>/", views.import_detail, name="import"),
]
