from django.urls import path
from django_bpaml_strava.views import index_page, athlete_page, view_activities, view_athlete_activity_chart
from django_bpaml_strava.views import fetch_and_view_activities, save_activity
from django_bpaml_strava.views import delete_activity
from django_bpaml_strava.views import fetch_and_save_activities, fetch_and_save_activities_all
from django_bpaml_strava.views import fetch_and_save_parkruns_all, fetch_and_save_parkruns
from django_bpaml_strava.views import delete_activities
from django_bpaml_strava.views import delete_activities_all
from django_bpaml_strava.views import leave_event, member
from django_bpaml_strava.views import volunteer
from django_bpaml_strava.views import view_athlete_activity_map
from django_bpaml_strava.views import calculate_deviation, calculate_deviations
from django_bpaml_strava.views import athletes_scores
from django_bpaml_strava.views import events_page

urlpatterns = [
  path('', events_page, name='events'),
  path('member-edit/', member, name='member-edit'),
  path('event/<int:event_id>/', index_page, name='index'),
  path('event/<int:event_id>/athlete/<str:strava_id>/', athlete_page, name='athlete'),
  path('event/<int:event_id>/view-activities/athlete/<int:strava_id>', view_activities, name='view-activities'),
  path('event/<int:event_id>/view-chart/athlete/<int:strava_id>', view_athlete_activity_chart, name='view-athlete-chart'),
  path('event/<int:event_id>/view-map/athlete/<int:strava_id>/activity/<int:activity_id>', view_athlete_activity_map, name='view-activity-map'),
  path('event/<int:event_id>/view-unsaved-activities-available-on-strava/athlete/<int:strava_id>', fetch_and_view_activities, name='view-unsaved-activities-available-on-strava'),
  path('event/<int:event_id>/save-activity/athlete/<int:strava_id>/activity/<int:activity_id>', save_activity, name='save-activity'),
  path('event/<int:event_id>/delete-activity/athlete/<int:strava_id>/activity/<int:activity_id>', delete_activity, name='delete-activity'),
  path('event/<int:event_id>/save-activities/athlete/<int:strava_id>', fetch_and_save_activities, name='save-activities'),
  path('event/<int:event_id>/save-activities-all', fetch_and_save_activities_all, name='save-activities-all'),
  path('event/<int:event_id>/save-parkruns/athlete/<int:strava_id>', fetch_and_save_parkruns, name='save-parkruns'),
  path('event/<int:event_id>/save-parkruns-all', fetch_and_save_parkruns_all, name='save-parkruns-all'),
  path('event/<int:event_id>/delete-activities/athlete/<int:strava_id>', delete_activities, name='delete-activities'),
  path('event/<int:event_id>/delete-activities-all', delete_activities_all, name='delete-activities-all'),
  path('event/<int:event_id>/member-edit/', member, name='event-member-edit'),
  path('event/<int:event_id>/leave', leave_event, name='leave-event'),
  path('event/<int:event_id>/volunteer/<int:strava_id>', volunteer, name='volunteer'),
  path('event/<int:event_id>/calculate-deviation/<int:strava_id>', calculate_deviation, name='calculate-deviation'),
  path('event/<int:event_id>/calculate-deviations-all', calculate_deviations, name='calculate-deviations-all'),
  path('event/<int:event_id>/athletes-scores', athletes_scores, name='athletes-scores'),
]
