"""A team that registers after the first round was created still joins it, while that round is running."""
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.hackathons.models import Round, RoundEntry, Team
from .helpers import make_hackathon, make_ps, make_user


class LateFirstRoundEntryTests(APITestCase):
    def setUp(self):
        self.hack = make_hackathon()
        self.hack.min_team_size = 1
        self.hack.save()
        self.ps = make_ps(self.hack)
        now = timezone.now()
        self.round1 = Round.objects.create(hackathon=self.hack, order=1, name='Idea review',
                                           starts_at=now - timezone.timedelta(days=1), ends_at=now + timezone.timedelta(days=5))
        self.round2 = Round.objects.create(hackathon=self.hack, order=2, name='Final')

    def _register(self):
        user = make_user()
        self.client.force_authenticate(user)
        resp = self.client.post(f'/api/hackathons/{self.hack.slug}/teams/',
                                {'name': f'Team {user.pk}', 'problem_statement': self.ps.id}, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        return Team.objects.get(pk=resp.data['id'])

    def test_late_team_joins_running_first_round_only(self):
        team = self._register()
        self.assertTrue(RoundEntry.objects.filter(round=self.round1, team=team).exists())
        self.assertFalse(RoundEntry.objects.filter(round=self.round2, team=team).exists())
        rounds = self.client.get(f'/api/hackathons/{self.hack.slug}/my-team/').data['rounds']
        self.assertIsNotNone(rounds[0]['entry'])

    def test_not_added_once_first_round_has_ended(self):
        self.round1.ends_at = timezone.now() - timezone.timedelta(minutes=1)
        self.round1.save()
        team = self._register()
        self.assertFalse(RoundEntry.objects.filter(round=self.round1, team=team).exists())

    def test_not_added_once_results_are_published(self):
        self.round1.results_published = True
        self.round1.save()
        team = self._register()
        self.assertFalse(RoundEntry.objects.filter(round=self.round1, team=team).exists())
