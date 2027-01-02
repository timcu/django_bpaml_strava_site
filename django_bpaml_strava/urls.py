from django.urls import path
from django_bpaml_strava.views import index_page, athlete_page, view_activities, view_athlete_activity_chart
from django_bpaml_strava.views import fetch_and_view_activities, save_activity
from django_bpaml_strava.views import delete_activity
from django_bpaml_strava.views import fetch_and_save_activities, fetch_and_save_activities_all
from django_bpaml_strava.views import fetch_and_save_parkruns_all, fetch_and_save_parkruns
from django_bpaml_strava.views import fetch_parkrun_events, upload_parkrun_pages
from django_bpaml_strava.views import delete_activities
from django_bpaml_strava.views import delete_activities_all
from django_bpaml_strava.views import leave_challenge, athlete_leave_challenge, member
from django_bpaml_strava.views import volunteer
from django_bpaml_strava.views import view_athlete_activity_map
from django_bpaml_strava.views import calculate_deviation, calculate_deviations
from django_bpaml_strava.views import athletes_scores
from django_bpaml_strava.views import challenges_page

urlpatterns = [
  path('', challenges_page, name='challenges'),
  path('member-edit/', member, name='member-edit'),
  path('challenge/<int:challenge_id>/', index_page, name='index'),
  path('challenge/<int:challenge_id>/athlete/<str:strava_id>/', athlete_page, name='athlete'),
  path('challenge/<int:challenge_id>/view-activities/athlete/<int:strava_id>', view_activities, name='view-activities'),
  path('challenge/<int:challenge_id>/view-chart/athlete/<int:strava_id>', view_athlete_activity_chart, name='view-athlete-chart'),
  path('challenge/<int:challenge_id>/view-map/athlete/<int:strava_id>/activity/<int:activity_id>', view_athlete_activity_map, name='view-activity-map'),
  path('challenge/<int:challenge_id>/view-unsaved-activities-available-on-strava/athlete/<int:strava_id>', fetch_and_view_activities, name='view-unsaved-activities-available-on-strava'),
  path('challenge/<int:challenge_id>/save-activity/athlete/<int:strava_id>/activity/<int:activity_id>', save_activity, name='save-activity'),
  path('challenge/<int:challenge_id>/delete-activity/athlete/<int:strava_id>/activity/<int:activity_id>', delete_activity, name='delete-activity'),
  path('challenge/<int:challenge_id>/save-activities/athlete/<int:strava_id>', fetch_and_save_activities, name='save-activities'),
  path('challenge/<int:challenge_id>/save-activities-all', fetch_and_save_activities_all, name='save-activities-all'),
  path('challenge/<int:challenge_id>/save-parkruns/athlete/<int:strava_id>', fetch_and_save_parkruns, name='save-parkruns'),
  path('challenge/<int:challenge_id>/save-parkruns-all', fetch_and_save_parkruns_all, name='save-parkruns-all'),
  path('challenge/<int:challenge_id>/save-parkrun-events', fetch_parkrun_events, name='save-parkrun-events'),
  path('challenge/<int:challenge_id>/upload-parkrun-pages', upload_parkrun_pages, name='upload-parkrun-pages'),
  path('challenge/<int:challenge_id>/delete-activities/athlete/<int:strava_id>', delete_activities, name='delete-activities'),
  path('challenge/<int:challenge_id>/delete-activities-all', delete_activities_all, name='delete-activities-all'),
  path('challenge/<int:challenge_id>/member-edit/', member, name='challenge-member-edit'),
  path('challenge/<int:challenge_id>/leave', leave_challenge, name='leave-challenge'),
  path('challenge/<int:challenge_id>/leave/athlete/<int:strava_id>', athlete_leave_challenge, name='athlete-leave-challenge'),
  path('challenge/<int:challenge_id>/volunteer/<int:strava_id>', volunteer, name='volunteer'),
  path('challenge/<int:challenge_id>/calculate-deviation/<int:strava_id>', calculate_deviation, name='calculate-deviation'),
  path('challenge/<int:challenge_id>/calculate-deviations-all', calculate_deviations, name='calculate-deviations-all'),
  path('challenge/<int:challenge_id>/athletes-scores', athletes_scores, name='athletes-scores'),
]
