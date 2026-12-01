"""Member details on a payment step: T-shirt sizes, a stay for members from other colleges and the organizers' own
questions, filled by the leader when paying and editable by organizers at any time."""
import csv
import io

from apps.hackathons.models import StepPayment, StepTeamDetails

from .test_payment_steps import StepCase, api

HOST = 'SRKR Engineering College'
CONFIG = {
    'tshirt': {'enabled': True, 'required': True},
    'accommodation': {'enabled': True, 'required': True},
    'questions': [{'label': 'Food preference', 'type': 'select', 'options': ['Veg', 'Non-veg'], 'required': False, 'audience': 'all'}],
}


class DetailsCase(StepCase):
    def setUp(self):
        super().setUp()
        self.hack.host_college = HOST
        self.hack.save(update_fields=['host_college'])
        for user in (self.leader, self.member_aff):
            user.other_college_name = HOST
            user.save(update_fields=['other_college_name'])
        for user in (self.member_plain, self.member_alumni):
            user.other_college_name = 'Vishnu Institute'
            user.save(update_fields=['other_college_name'])
        reply = api(self.admin).patch(f'{self.base}/payment-steps/{self.step.id}/', {'member_details': CONFIG}, format='json')
        self.assertEqual(reply.status_code, 200, reply.data)

    def complete(self, **overrides):
        """Every member answered: the two outside members need no stay, unless overridden."""
        answers = {
            str(self.leader.pk): {'tshirt_size': 'M'},
            str(self.member_aff.pk): {'tshirt_size': 'L'},
            str(self.member_plain.pk): {'tshirt_size': 'S', 'stay_needed': 'Yes', 'stay_gender': 'Female', 'stay_arrival': '2026-12-17T21:30'},
            str(self.member_alumni.pk): {'tshirt_size': 'XL', 'stay_needed': 'No'},
        }
        answers.update(overrides)
        return answers

    def pay_with(self, answers, reference='UPI-555'):
        file_id = self.upload()
        return api(self.leader).post(f'{self.base}/payment-steps/{self.step.id}/pay/', {
            'transaction_id': reference, 'payment_file_id': file_id, 'member_details': answers,
        }, format='json')

    def admin_save(self, answers, team=None, user=None):
        team = team or self.team
        return api(user or self.admin).put(
            f'{self.base}/payment-steps/{self.step.id}/teams/{team.id}/details/', {'member_details': answers}, format='json',
        )


class Configuring(DetailsCase):
    def test_presets_expand_into_questions_in_order(self):
        step = api(self.admin).get(f'{self.base}/payment-steps/').data[0]
        keys = [(q['key'], q['audience']) for q in step['member_questions']]
        self.assertEqual(keys, [
            ('tshirt_size', 'all'), ('stay_needed', 'outside'), ('stay_gender', 'outside'), ('stay_arrival', 'outside'),
            ('food_preference', 'all'),
        ])
        self.assertEqual(step['member_questions'][0]['options'], ['XS', 'S', 'M', 'L', 'XL', 'XXL', '3XL'])

    def test_admin_edits_the_sizes_and_bad_settings_are_refused(self):
        url = f'{self.base}/payment-steps/{self.step.id}/'
        reply = api(self.admin).patch(url, {'member_details': {**CONFIG, 'tshirt': {'enabled': True, 'sizes': ['S', 'M', 'L']}}}, format='json')
        self.assertEqual(reply.data['member_questions'][0]['options'], ['S', 'M', 'L'])
        bad = {**CONFIG, 'questions': [{'label': 'X', 'type': 'text', 'audience': 'aliens'}]}
        self.assertEqual(api(self.admin).patch(url, {'member_details': bad}, format='json').data['field'], 'member_details')

    def test_a_custom_question_cannot_take_a_preset_key(self):
        config = {**CONFIG, 'questions': [{'key': 'tshirt_size', 'label': 'Shirt', 'type': 'text'}]}
        reply = api(self.admin).patch(f'{self.base}/payment-steps/{self.step.id}/', {'member_details': config}, format='json')
        self.assertEqual([q['key'] for q in reply.data['member_questions']].count('tshirt_size'), 1)


class LeaderFills(DetailsCase):
    def test_the_team_sees_who_is_from_outside(self):
        block = self.mine()[0]['details']
        outside = {m['user_id']: m['outside'] for m in block['members']}
        self.assertEqual(outside, {self.leader.pk: False, self.member_aff.pk: False, self.member_plain.pk: True, self.member_alumni.pk: True})
        self.assertEqual((block['editable'], block['complete']), (True, False))
        self.assertFalse(self.mine(self.member_plain)[0]['details']['editable'])

    def test_paying_needs_every_required_answer(self):
        answers = self.complete()
        del answers[str(self.member_alumni.pk)]['stay_needed']
        reply = self.pay_with(answers)
        self.assertEqual((reply.status_code, reply.data['code']), (400, 'ANSWER_REQUIRED'))
        self.assertFalse(StepPayment.objects.exists())

    def test_a_stay_needs_gender_and_arrival(self):
        answers = self.complete(**{str(self.member_alumni.pk): {'tshirt_size': 'XL', 'stay_needed': 'Yes'}})
        self.assertEqual(self.pay_with(answers).data['code'], 'ANSWER_REQUIRED')

    def test_the_details_are_kept_and_questions_not_asked_are_dropped(self):
        answers = self.complete(**{str(self.leader.pk): {'tshirt_size': 'M', 'stay_needed': 'Yes', 'stay_gender': 'Male'}})
        self.assertEqual(self.pay_with(answers).status_code, 201)
        saved = StepTeamDetails.objects.get(team=self.team).answers
        self.assertEqual(saved[str(self.leader.pk)], {'tshirt_size': 'M'})  # from the host college: no stay
        self.assertEqual(saved[str(self.member_plain.pk)]['stay_gender'], 'Female')
        self.assertTrue(self.mine()[0]['details']['complete'])

    def test_the_leader_edits_until_the_payment_is_verified(self):
        self.pay_with(self.complete())
        url = f'{self.base}/payment-steps/{self.step.id}/details/'
        changed = self.complete(**{str(self.leader.pk): {'tshirt_size': 'XXL'}})
        self.assertEqual(api(self.leader).put(url, {'member_details': changed}, format='json').status_code, 200)
        self.assertEqual(StepTeamDetails.objects.get().answers[str(self.leader.pk)]['tshirt_size'], 'XXL')
        self.assertEqual(api(self.member_plain).put(url, {'member_details': changed}, format='json').status_code, 403)
        self.act(StepPayment.objects.get().id, 'verify')
        reply = api(self.leader).put(url, {'member_details': self.complete()}, format='json')
        self.assertEqual((reply.status_code, reply.data['code']), (409, 'DETAILS_LOCKED'))
        self.assertFalse(self.mine()[0]['details']['editable'])

    def test_without_a_host_college_everyone_is_asked_about_a_stay(self):
        self.hack.host_college = ''
        self.hack.save(update_fields=['host_college'])
        self.assertTrue(all(m['outside'] for m in self.mine()[0]['details']['members']))


class OrganizersEdit(DetailsCase):
    def test_an_organizer_adds_details_for_a_team_that_has_not_paid(self):
        reply = self.admin_save({str(self.leader.pk): {'tshirt_size': 'S'}})
        self.assertEqual(reply.status_code, 200, reply.data)
        row = reply.data['rows'][0]
        self.assertEqual((row['details']['answers'][str(self.leader.pk)], row['details']['complete']), ({'tshirt_size': 'S'}, False))

    def test_an_organizer_corrects_details_after_verification(self):
        self.pay_with(self.complete())
        self.act(StepPayment.objects.get().id, 'verify')
        reply = self.admin_save(self.complete(**{str(self.member_plain.pk): {'tshirt_size': 'M', 'stay_needed': 'No'}}))
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(StepTeamDetails.objects.get().answers[str(self.member_plain.pk)], {'tshirt_size': 'M', 'stay_needed': 'No'})

    def test_organizer_answers_are_still_checked(self):
        reply = self.admin_save({str(self.leader.pk): {'tshirt_size': 'Huge'}})
        self.assertEqual(reply.data['code'], 'ANSWER_INVALID')

    def test_only_organizers_and_only_for_teams_of_the_step(self):
        self.assertEqual(self.admin_save({}, user=self.leader).status_code, 403)
        self.assertEqual(self.admin_save({}, team=self.other).status_code, 404)


class Planning(DetailsCase):
    def test_the_summary_counts_sizes_stays_and_arrivals(self):
        self.pay_with(self.complete())
        summary = api(self.admin).get(f'{self.base}/payment-steps/{self.step.id}/queue/').data['summary']
        submitted = summary['submitted']
        sizes = {c['option']: c['count'] for c in submitted['questions'][0]['counts']}
        self.assertEqual((sizes['M'], sizes['L'], sizes['S'], sizes['XL'], sizes['XXL']), (1, 1, 1, 1, 0))
        genders = {c['option']: c['count'] for q in submitted['questions'] if q['key'] == 'stay_gender' for c in q['counts']}
        self.assertEqual(genders, {'Male': 0, 'Female': 1})
        self.assertEqual(submitted['arrivals'], [{'hour': '2026-12-17T21:00:00', 'count': 1}])
        self.assertEqual((submitted['teams'], submitted['members'], submitted['incomplete_teams']), (1, 4, 0))
        self.assertEqual(summary['verified']['teams'], 0)

    def test_the_export_has_one_row_per_member_with_the_details(self):
        self.pay_with(self.complete())
        reply = api(self.admin).get(f'{self.base}/export/step-members/', {'step': self.step.id})
        self.assertEqual(reply.status_code, 200)
        rows = list(csv.reader(io.StringIO(reply.content.decode('utf-8-sig'))))
        header = rows[0]
        self.assertIn('T-shirt size', header)
        self.assertEqual(len(rows), 5)
        plain = next(r for r in rows[1:] if r[header.index('Name')] == f'{self.member_plain.first_name} Last')
        self.assertEqual((plain[header.index('Outside College')], plain[header.index('Gender (for the hostel)')]), ('Yes', 'Female'))
