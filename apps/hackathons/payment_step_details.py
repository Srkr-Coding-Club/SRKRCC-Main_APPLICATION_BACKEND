"""
Member details on a payment step: what the team leader tells about each member when paying (a T-shirt size, whether a
member from another college needs a place to stay the night before, and the organizers' own questions).

The organizers configure it per step (``PaymentStep.member_details``); it expands into one flat list of questions that
both the pay form and the organizers' editor render. A question can be asked of everyone or only of members from
outside the host college, and can depend on another answer (gender and arrival only when a stay is needed).
Answers live in ``StepTeamDetails``, keyed by member. Pure logic only: who may read or write them is payment_steps.py.
"""
from __future__ import annotations

from collections import Counter

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from .config_validation import clean_registration_questions
from .errors import HackathonError
from .models import Hackathon, PaymentStep, StepTeamDetails, Team
from .registration import _profile_value, clean_question_answers

DEFAULT_TSHIRT_SIZES = ['XS', 'S', 'M', 'L', 'XL', 'XXL', '3XL']
MAX_TSHIRT_SIZES = 12
YES, NO = 'Yes', 'No'
STAY_GENDERS = ['Male', 'Female']

TSHIRT_KEY = 'tshirt_size'
STAY_KEY = 'stay_needed'
STAY_GENDER_KEY = 'stay_gender'
STAY_ARRIVAL_KEY = 'stay_arrival'
RESERVED_KEYS = {TSHIRT_KEY, STAY_KEY, STAY_GENDER_KEY, STAY_ARRIVAL_KEY}

AUDIENCE_ALL, AUDIENCE_OUTSIDE = 'all', 'outside'
AUDIENCES = (AUDIENCE_ALL, AUDIENCE_OUTSIDE)
#: Answers that are counted in the summary (free text and numbers are only listed in the export).
COUNTED_TYPES = ('select', 'checkbox')


# --- the organizers' configuration ------------------------------------------------------------------------------

def clean_config(value) -> dict:
    """Normalise ``PaymentStep.member_details``; raises HackathonError(field='member_details')."""
    if value in (None, ''):
        return {}
    if not isinstance(value, dict):
        raise HackathonError('Member details must be an object.', 'INVALID', field='member_details')
    tshirt = value.get('tshirt') or {}
    stay = value.get('accommodation') or {}
    if not isinstance(tshirt, dict) or not isinstance(stay, dict):
        raise HackathonError('Member details are malformed.', 'INVALID', field='member_details')
    sizes = list(dict.fromkeys(' '.join(str(size).split())[:20] for size in (tshirt.get('sizes') or DEFAULT_TSHIRT_SIZES) if str(size).strip()))
    if not 2 <= len(sizes) <= MAX_TSHIRT_SIZES:
        raise HackathonError(f'Give between 2 and {MAX_TSHIRT_SIZES} T-shirt sizes.', 'INVALID', field='member_details')
    return {
        'tshirt': {'enabled': bool(tshirt.get('enabled')), 'required': bool(tshirt.get('required', True)), 'sizes': sizes},
        'accommodation': {'enabled': bool(stay.get('enabled')), 'required': bool(stay.get('required', True))},
        'questions': _clean_custom_questions(value.get('questions') or []),
    }


def _clean_custom_questions(raw) -> list[dict]:
    try:
        questions = clean_registration_questions(raw)
    except serializers.ValidationError as exc:
        detail = exc.detail[0] if isinstance(exc.detail, list) else exc.detail
        raise HackathonError(str(detail), 'INVALID', field='member_details')
    raw_by_position = raw if isinstance(raw, list) else []
    used = set(RESERVED_KEYS)
    for position, question in enumerate(questions):
        key, suffix = question['key'], 2
        while key in used:
            key, suffix = f"{question['key']}_{suffix}", suffix + 1
        used.add(key)
        question['key'] = key
        audience = raw_by_position[position].get('audience', AUDIENCE_ALL)
        if audience not in AUDIENCES:
            raise HackathonError('Ask a question of everyone or only of outside members.', 'INVALID', field='member_details')
        question['audience'] = audience
    return questions


def questions(step: PaymentStep) -> list[dict]:
    """The step's questions in the order they are asked, presets first."""
    config = step.member_details or {}
    tshirt = config.get('tshirt') or {}
    stay = config.get('accommodation') or {}
    asked: list[dict] = []
    if tshirt.get('enabled'):
        asked.append({
            'key': TSHIRT_KEY, 'label': 'T-shirt size', 'type': 'select', 'options': tshirt.get('sizes') or DEFAULT_TSHIRT_SIZES,
            'required': bool(tshirt.get('required', True)), 'audience': AUDIENCE_ALL,
        })
    if stay.get('enabled'):
        needs_stay = {'key': STAY_KEY, 'equals': YES}
        asked += [
            {'key': STAY_KEY, 'label': 'Needs a stay the night before', 'type': 'select', 'options': [YES, NO],
             'required': bool(stay.get('required', True)), 'audience': AUDIENCE_OUTSIDE},
            {'key': STAY_GENDER_KEY, 'label': 'Gender (for the hostel)', 'type': 'select', 'options': STAY_GENDERS,
             'required': True, 'audience': AUDIENCE_OUTSIDE, 'show_if': needs_stay},
            {'key': STAY_ARRIVAL_KEY, 'label': 'Arrival time', 'type': 'datetime',
             'required': True, 'audience': AUDIENCE_OUTSIDE, 'show_if': needs_stay},
        ]
    asked += [{**question, 'audience': question.get('audience', AUDIENCE_ALL)} for question in config.get('questions') or []]
    return asked


# --- who is asked what ------------------------------------------------------------------------------------------

def is_outside(hackathon: Hackathon, user) -> bool:
    """From another college than the host. Without a host college set everyone counts as outside, so nobody who may
    need a stay is skipped."""
    host = ' '.join((hackathon.host_college or '').split()).lower()
    if not host:
        return True
    return ' '.join(_profile_value(user, 'college').split()).lower() != host


def _member_name(user) -> str:
    return f'{user.first_name} {user.last_name}'.strip() or user.email


def _memberships(team: Team) -> list:
    """Uses the team's prefetched members when the caller loaded them (the organizers' queue does)."""
    prefetched = 'memberships' in getattr(team, '_prefetched_objects_cache', {})
    members = team.memberships.all() if prefetched else team.memberships.select_related('user', 'user__college')
    return sorted(members, key=lambda m: (m.joined_at, m.pk))


def _clean_member(asked: list[dict], given, *, outside: bool, enforce_required: bool, who: str) -> dict:
    """One member's answers: the questions for their audience, then the ones that depend on those answers."""
    mine = [q for q in asked if q['audience'] == AUDIENCE_ALL or outside]
    answers = clean_question_answers([q for q in mine if not q.get('show_if')], given, enforce_required=enforce_required, who=who)
    shown = [q for q in mine if q.get('show_if') and answers.get(q['show_if']['key']) == q['show_if']['equals']]
    answers.update(clean_question_answers(shown, given, enforce_required=enforce_required, who=who))
    return answers


def clean_team_answers(step: PaymentStep, team: Team, raw, *, enforce_required: bool) -> dict:
    """{"<user id>": {key: value}} for the team's current members; answers for anyone else are dropped."""
    asked = questions(step)
    raw = raw if isinstance(raw, dict) else {}
    cleaned = {}
    for membership in _memberships(team):
        given = raw.get(str(membership.user_id))
        cleaned[str(membership.user_id)] = _clean_member(
            asked, given if isinstance(given, dict) else {}, outside=is_outside(step.hackathon, membership.user),
            enforce_required=enforce_required, who=_member_name(membership.user),
        )
    return cleaned


def stored_answers(step: PaymentStep, team: Team) -> dict:
    row = StepTeamDetails.objects.filter(step=step, team=team).only('answers').first()
    return row.answers if row else {}


def is_complete(step: PaymentStep, team: Team, answers: dict) -> bool:
    try:
        clean_team_answers(step, team, answers, enforce_required=True)
    except HackathonError:
        return False
    return True


def save(step: PaymentStep, team: Team, answers: dict, user) -> StepTeamDetails:
    row, _ = StepTeamDetails.objects.update_or_create(step=step, team=team, defaults={'answers': answers, 'updated_by': user})
    return row


def team_block(step: PaymentStep, team: Team, answers: dict | None = None, *, editable: bool) -> dict:
    """What a form needs to show and edit one team's details: the questions, its members and their answers."""
    answers = stored_answers(step, team) if answers is None else answers
    return {
        'questions': questions(step),
        'members': [
            {'user_id': m.user_id, 'name': _member_name(m.user), 'outside': is_outside(step.hackathon, m.user)}
            for m in _memberships(team)
        ],
        'answers': answers, 'editable': editable, 'complete': is_complete(step, team, answers),
    }


# --- the organizers' planning view ------------------------------------------------------------------------------

def _arrival_hour(value: str):
    """Arrivals are grouped by the hour, in the event's time zone."""
    when = parse_datetime(value or '')
    if when is None:
        return None
    if timezone.is_aware(when):
        when = timezone.make_naive(when)
    return when.replace(minute=0, second=0, microsecond=0)


def summary(step: PaymentStep, teams: list[Team], answers_by_team: dict[int, dict]) -> dict:
    """Counts over these teams' members: every dropdown and yes/no answer, the stays by gender and the arrivals."""
    asked = questions(step)
    counted = [q for q in asked if q['type'] in COUNTED_TYPES]
    tallies = {q['key']: Counter() for q in counted}
    arrivals: Counter = Counter()
    members = incomplete = 0
    for team in teams:
        answers = answers_by_team.get(team.pk, {})
        if not is_complete(step, team, answers):
            incomplete += 1
        for membership in team.memberships.all():
            members += 1
            mine = answers.get(str(membership.user_id)) or {}
            for question in counted:
                if question['key'] in mine:
                    tallies[question['key']][YES if mine[question['key']] is True else str(mine[question['key']])] += 1
            hour = _arrival_hour(mine.get(STAY_ARRIVAL_KEY)) if mine.get(STAY_KEY) == YES else None
            if hour is not None:
                arrivals[hour] += 1
    return {
        'teams': len(teams), 'members': members, 'incomplete_teams': incomplete,
        'questions': [
            {'key': q['key'], 'label': q['label'], 'counts': [
                {'option': option, 'count': tallies[q['key']].get(option, 0)}
                for option in (q.get('options') or [YES])
            ]}
            for q in counted
        ],
        'arrivals': [{'hour': hour.isoformat(), 'count': count} for hour, count in sorted(arrivals.items())],
    }
