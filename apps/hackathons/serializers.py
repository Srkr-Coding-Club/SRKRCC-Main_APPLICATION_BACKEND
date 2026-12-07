from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers

from apps.core.image_urls import normalize_image_url
from apps.forms.models import ProfileField
from . import check_in_sessions, config_validation as config, idea_files
from .link_rules import clean_link
from .models import (
    AnnouncementAudience, EntryStatus, Hackathon, HackathonAnnouncement, HackathonStage, InviteStatus,
    PaymentStage, ProblemStatement, Round, RoundEntry, Submission, Team, TeamInvite, TeamMember, TeamStatus,
)

MAX_IDEA_FEE = 100000


class HackathonSerializer(serializers.ModelSerializer):
    form_slug = serializers.CharField(source='registration_form.slug', read_only=True)
    form_title = serializers.CharField(source='registration_form.title', read_only=True)
    registration_count = serializers.IntegerField(read_only=True, default=0)
    team_count = serializers.IntegerField(read_only=True, default=0)
    # Teams that actually meet the minimum size; team_count also includes ones still forming.
    registered_team_count = serializers.IntegerField(read_only=True, default=0)
    is_hidden = serializers.SerializerMethodField()
    is_manually_hidden = serializers.SerializerMethodField()
    is_registration_open = serializers.BooleanField(read_only=True)
    waitlisted_team_count = serializers.IntegerField(read_only=True, default=0)
    is_full = serializers.SerializerMethodField()
    has_payment_steps = serializers.SerializerMethodField()
    submissions_open = serializers.SerializerMethodField()
    results_published = serializers.SerializerMethodField()
    problems_revealed = serializers.SerializerMethodField()
    # Only whether (and which) QR exists; the image itself is served through a short-lived link to the people who must pay.
    payment_qr_id = serializers.SerializerMethodField()

    class Meta:
        model = Hackathon
        fields = [
            'id', 'title', 'slug', 'theme', 'description',
            'prize_pool', 'banner_image', 'banner_crop', 'status', 'start_date', 'end_date',
            'visible_from', 'visible_until', 'is_hidden', 'is_manually_hidden', 'registration_form',
            'form_slug', 'form_title', 'registration_count', 'team_count', 'registered_team_count',
            'mode', 'venue', 'organizer_name', 'logo_image', 'tags', 'prizes', 'problem_domains',
            'registration_opens_at', 'registration_closes_at', 'min_team_size', 'max_team_size',
            'team_edits_locked', 'withdrawal_policy', 'withdrawal_deadline', 'allow_open_innovation', 'required_profile_fields', 'faq', 'is_registration_open',
            'features', 'max_teams', 'max_participants', 'waitlist_enabled', 'eligibility', 'host_college', 'rules',
            'require_rules_acceptance', 'registration_questions', 'problem_statements_reveal_at',
            'submission_opens_at', 'submission_deadline', 'idea_opens_at', 'idea_deadline', 'check_in_opens_at', 'check_in_closes_at', 'check_in_days', 'check_in_slots_per_day', 'idea_review_required',
            'payment_stage', 'payment_qr_id', 'idea_fee_amount', 'idea_payment_note', 'idea_template_url', 'idea_deck_required', 'idea_linkedin_required', 'idea_edits_enabled', 'idea_edits_until',
            'idea_round', 'project_requires_approved_idea', 'results_published_at', 'show_leaderboard',
            'certificate_config', 'mentors', 'judges', 'sponsors', 'contacts', 'community_links', 'venue_map_url',
            'waitlisted_team_count', 'is_full', 'has_payment_steps', 'submissions_open', 'results_published', 'problems_revealed',
            'created_at', 'updated_at',
        ]
        # idea_round is set through POST /{slug}/ideas/link-round/, which also copies the decisions already made.
        read_only_fields = ['status', 'results_published_at', 'idea_round']
        extra_kwargs = {
            'check_in_days': {'min_value': 1, 'max_value': check_in_sessions.MAX_DAYS},
            'check_in_slots_per_day': {'min_value': 1, 'max_value': len(check_in_sessions.SLOT_ORDER)},
        }

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        if instance.feature('check_in'):
            # Days, slots or the event dates may have changed: bring the check-in sessions in line.
            check_in_sessions.sync(instance)
        return instance

    def get_payment_qr_id(self, obj):
        return str(obj.idea_payment_qr_id) if obj.idea_payment_qr_id else None

    def get_has_payment_steps(self, obj) -> bool:
        """An active payment step exists: the team dashboard asks for its payments only then. Annotated in the views'
        querysets, so a listing costs no extra query."""
        annotated = getattr(obj, 'has_payment_steps', None)
        return annotated if annotated is not None else obj.payment_steps.filter(is_active=True).exists()

    def get_is_full(self, obj) -> bool:
        if not obj.max_teams:
            return False
        placed = obj.teams.filter(
            status__in=(TeamStatus.FORMING, TeamStatus.REGISTERED), is_waitlisted=False,
        ).count()
        return placed >= obj.max_teams

    def get_submissions_open(self, obj) -> bool:
        if not obj.feature('submissions'):
            return False
        now = timezone.now()
        return (not obj.submission_opens_at or obj.submission_opens_at <= now) and (
            not obj.submission_deadline or now < obj.submission_deadline
        )

    def get_results_published(self, obj) -> bool:
        return obj.results_published_at is not None

    def get_problems_revealed(self, obj) -> bool:
        return not obj.problem_statements_reveal_at or obj.problem_statements_reveal_at <= timezone.now()

    def validate_features(self, value):
        return config.clean_features(value)

    def validate_eligibility(self, value):
        return config.clean_eligibility(value)

    def validate_registration_questions(self, value):
        return config.clean_registration_questions(value)

    def validate_host_college(self, value):
        return ' '.join(str(value or '').split())

    def validate_certificate_config(self, value):
        return config.clean_certificate_config(value)

    def validate_mentors(self, value):
        return config.clean_people(value, kind='mentors')

    def validate_judges(self, value):
        return config.clean_people(value, kind='judges')

    def validate_sponsors(self, value):
        return config.clean_sponsors(value)

    def validate_contacts(self, value):
        return config.clean_contacts(value)

    def validate_community_links(self, value):
        return config.clean_community_links(value)

    def get_is_hidden(self, obj) -> bool:
        """See EventSerializer.get_is_hidden - identical window logic."""
        if obj.hidden_at:
            return True
        now = timezone.now()
        if obj.visible_from and obj.visible_from > now:
            return True
        if obj.visible_until and obj.visible_until <= now:
            return True
        return False

    def get_is_manually_hidden(self, obj) -> bool:
        return obj.hidden_at is not None

    def validate_banner_image(self, value):
        return normalize_image_url(value)

    def validate_idea_template_url(self, value):
        return clean_link(value, 'The template link', kind='drive')

    def validate_logo_image(self, value):
        return normalize_image_url(value)

    BANNER_CROP_LIMITS = {'x': (0, 100), 'y': (0, 100), 'zoom': (1, 3)}
    REQUIRED_BANNER_CROP_KEYS = {'x', 'y', 'zoom'}
    ALLOWED_BANNER_CROP_KEYS = {'x', 'y', 'zoom', 'mode'}

    def validate_banner_crop(self, value):
        if value in (None, {}):
            return {}
        if (
            not isinstance(value, dict)
            or set(value) - self.ALLOWED_BANNER_CROP_KEYS
            or not self.REQUIRED_BANNER_CROP_KEYS.issubset(set(value))
        ):
            raise serializers.ValidationError('Must be {x, y, zoom} (with optional mode).')
        cleaned = {}
        for key, (low, high) in self.BANNER_CROP_LIMITS.items():
            number = value.get(key)
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not low <= number <= high:
                raise serializers.ValidationError(f'{key} must be a number between {low} and {high}.')
            cleaned[key] = round(float(number), 2)
        mode = value.get('mode')
        if mode in ('crop', 'full'):
            cleaned['mode'] = mode
        elif mode is not None:
            raise serializers.ValidationError("mode must be 'crop' or 'full'.")
        return cleaned

    MAX_TAGS = 10
    MAX_PRIZES = 12
    MAX_DOMAINS = 30

    def validate_problem_domains(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list of domain names.')
        if len(value) > self.MAX_DOMAINS:
            raise serializers.ValidationError(f'At most {self.MAX_DOMAINS} domains.')
        cleaned = []
        for item in value:
            name = ' '.join(str(item).split())
            if not name:
                continue
            if len(name) > 100:
                raise serializers.ValidationError('Each domain is limited to 100 characters.')
            if name.lower() not in {existing.lower() for existing in cleaned}:
                cleaned.append(name)
        return cleaned

    def validate_tags(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list of short labels.')
        if len(value) > self.MAX_TAGS:
            raise serializers.ValidationError(f'At most {self.MAX_TAGS} tags.')
        cleaned = []
        for tag in value:
            label = str(tag).strip()
            if not label:
                continue
            if len(label) > 40:
                raise serializers.ValidationError('Each tag is limited to 40 characters.')
            if label.lower() not in {existing.lower() for existing in cleaned}:
                cleaned.append(label)
        return cleaned

    def validate_prizes(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list of {title, amount, description}.')
        if len(value) > self.MAX_PRIZES:
            raise serializers.ValidationError(f'At most {self.MAX_PRIZES} prizes.')
        cleaned = []
        for item in value:
            if not isinstance(item, dict):
                raise serializers.ValidationError('Every prize needs a title.')
            title = str(item.get('title', '')).strip()
            amount = str(item.get('amount', '')).strip()
            description = str(item.get('description', '')).strip()
            if not title:
                raise serializers.ValidationError('Every prize needs a title.')
            if len(title) > 100 or len(amount) > 60 or len(description) > 500:
                raise serializers.ValidationError('Prize title (100), amount (60) and description (500) are too long.')
            cleaned.append({'title': title, 'amount': amount, 'description': description})
        return cleaned

    MAX_FAQ_ITEMS = 20

    def validate_faq(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list of {question, answer}.')
        if len(value) > self.MAX_FAQ_ITEMS:
            raise serializers.ValidationError(f'At most {self.MAX_FAQ_ITEMS} questions.')
        cleaned = []
        for item in value:
            question = str((item or {}).get('question', '')).strip() if isinstance(item, dict) else ''
            answer = str((item or {}).get('answer', '')).strip() if isinstance(item, dict) else ''
            if not question or not answer:
                raise serializers.ValidationError('Every FAQ entry needs both a question and an answer.')
            if len(question) > 200 or len(answer) > 2000:
                raise serializers.ValidationError('Questions are limited to 200 characters and answers to 2000.')
            cleaned.append({'question': question, 'answer': answer})
        return cleaned

    RESERVED_SLUGS = {'my-teams', 'my-invites', 'teams', 'invites', 'submissions', 'certificates'}

    def validate_slug(self, value):
        if self.instance is not None and value != self.instance.slug:
            raise serializers.ValidationError('The slug cannot be changed after creation: it is part of every shared link.')
        if self.instance is None and value in self.RESERVED_SLUGS:
            raise serializers.ValidationError('That slug is reserved. Choose another.')
        return value

    def validate_required_profile_fields(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list.')
        allowed = set(ProfileField.values)
        bad = [v for v in value if v not in allowed]
        if bad:
            raise serializers.ValidationError(f"Unknown profile field(s): {', '.join(map(str, bad))}.")
        return list(dict.fromkeys(value))

    def _check_domains_still_cover_statements(self, attrs):
        """Every domain a problem statement uses must stay in the configured list."""
        if self.instance is None or 'problem_domains' not in attrs:
            return
        kept = {name.lower() for name in attrs['problem_domains']}
        missing = sorted({
            statement_domain for statement_domain in self.instance.problem_statements.values_list('domain', flat=True)
            if statement_domain and statement_domain.lower() not in kept
        })
        if missing:
            raise serializers.ValidationError({
                'problem_domains': f"These domains are used by problem statements and must stay in the list: {', '.join(missing)}. "
                                   'Move or delete those statements first.',
            })

    def validate(self, attrs):
        self._check_domains_still_cover_statements(attrs)
        lo = attrs.get('min_team_size', getattr(self.instance, 'min_team_size', 1))
        hi = attrs.get('max_team_size', getattr(self.instance, 'max_team_size', 4))
        if lo < 1:
            raise serializers.ValidationError({'min_team_size': 'Must be at least 1.'})
        if hi < lo:
            raise serializers.ValidationError({'max_team_size': 'Must be greater than or equal to the minimum team size.'})
        if self.instance is not None and 'max_team_size' in attrs:
            largest = (
                self.instance.teams.filter(status__in=(TeamStatus.FORMING, TeamStatus.REGISTERED))
                .annotate(size=Count('memberships')).order_by('-size').values_list('size', flat=True).first() or 0
            )
            if hi < largest:
                raise serializers.ValidationError({
                    'max_team_size': f'A team already has {largest} members. Remove members first or choose at least {largest}.',
                })
        start = attrs.get('start_date', getattr(self.instance, 'start_date', None))
        end = attrs.get('end_date', getattr(self.instance, 'end_date', None))
        if ('start_date' in attrs or 'end_date' in attrs) and start and end and end <= start:
            raise serializers.ValidationError({'end_date': 'Must be after the start date.'})
        shown_from = attrs.get('visible_from', getattr(self.instance, 'visible_from', None))
        shown_until = attrs.get('visible_until', getattr(self.instance, 'visible_until', None))
        if ('visible_from' in attrs or 'visible_until' in attrs) and shown_from and shown_until and shown_until <= shown_from:
            raise serializers.ValidationError({'visible_until': 'Must be after the "visible from" time.'})
        reg_closes = attrs.get('registration_closes_at', getattr(self.instance, 'registration_closes_at', None))
        if ('registration_closes_at' in attrs or 'end_date' in attrs) and reg_closes and end and reg_closes > end:
            raise serializers.ValidationError({'registration_closes_at': 'Registration must close before the hackathon ends.'})
        opens = attrs.get('registration_opens_at', getattr(self.instance, 'registration_opens_at', None))
        closes = attrs.get('registration_closes_at', getattr(self.instance, 'registration_closes_at', None))
        if opens and closes and closes <= opens:
            raise serializers.ValidationError({'registration_closes_at': 'Must be after the registration opening time.'})
        idea_opens = attrs.get('idea_opens_at', getattr(self.instance, 'idea_opens_at', None))
        idea_deadline = attrs.get('idea_deadline', getattr(self.instance, 'idea_deadline', None))
        if idea_opens and idea_deadline and idea_deadline <= idea_opens:
            raise serializers.ValidationError({'idea_deadline': 'Must be after the time idea submission opens.'})
        ci_opens = attrs.get('check_in_opens_at', getattr(self.instance, 'check_in_opens_at', None))
        ci_closes = attrs.get('check_in_closes_at', getattr(self.instance, 'check_in_closes_at', None))
        if ci_opens and ci_closes and ci_closes <= ci_opens:
            raise serializers.ValidationError({'check_in_closes_at': 'Must be after the time check-in opens.'})
        project_deadline = attrs.get('submission_deadline', getattr(self.instance, 'submission_deadline', None))
        if idea_deadline and project_deadline and idea_deadline > project_deadline:
            raise serializers.ValidationError({'idea_deadline': 'The idea phase must end before the project deadline.'})
        sub_opens = attrs.get('submission_opens_at', getattr(self.instance, 'submission_opens_at', None))
        sub_deadline = attrs.get('submission_deadline', getattr(self.instance, 'submission_deadline', None))
        if sub_opens and sub_deadline and sub_deadline <= sub_opens:
            raise serializers.ValidationError({'submission_deadline': 'Must be after the time submissions open.'})
        self._check_payment_stage(attrs)
        self._check_idea_settings(attrs)
        self._check_capacity(attrs)
        return attrs

    def _check_payment_stage(self, attrs):
        """A fee set without saying when it is paid keeps meaning "with the idea"; the stage cannot leave registration while payments wait."""
        current = getattr(self.instance, 'payment_stage', PaymentStage.NONE)
        stage = attrs.get('payment_stage', current)
        fee = attrs.get('idea_fee_amount', getattr(self.instance, 'idea_fee_amount', 0)) or 0
        if 'payment_stage' not in attrs and 'idea_fee_amount' in attrs and fee and stage == PaymentStage.NONE:
            attrs['payment_stage'] = stage = PaymentStage.IDEA
        if self.instance is not None and current == PaymentStage.REGISTRATION and stage != PaymentStage.REGISTRATION:
            waiting = self.instance.teams.filter(status=TeamStatus.PAYMENT_PENDING).count()
            if waiting:
                raise serializers.ValidationError({
                    'payment_stage': f'{waiting} {"team is" if waiting == 1 else "teams are"} waiting for a payment check. Verify or reject them before changing when the fee is paid.',
                })

    def _check_idea_settings(self, attrs):
        """The payment, slides and edit-window choices must make sense together."""
        def value(name, default):
            return attrs.get(name, getattr(self.instance, name, default))

        fee = value('idea_fee_amount', 0) or 0
        if fee > MAX_IDEA_FEE:
            raise serializers.ValidationError({'idea_fee_amount': f'The fee can be at most \u20b9{MAX_IDEA_FEE}.'})
        if len(value('idea_payment_note', '') or '') > 1000:
            raise serializers.ValidationError({'idea_payment_note': 'Keep the payment note under 1000 characters.'})
        needs_files = ('idea_fee_amount', 'idea_deck_required', 'payment_stage')
        if any(name in attrs for name in needs_files) and (fee or value('idea_deck_required', False)) and not idea_files.available():
            raise serializers.ValidationError({
                'idea_fee_amount' if fee else 'idea_deck_required':
                    'Uploading files is switched off on this server (FORM_UPLOADS_BACKEND is not s3), so a payment screenshot or slides file cannot be required.',
            })
        until, opens = value('idea_edits_until', None), value('idea_opens_at', None)
        if until and opens and until <= opens:
            raise serializers.ValidationError({'idea_edits_until': 'Must be after the time idea submission opens.'})

    def _check_capacity(self, attrs):
        """A cap below what is already placed would silently orphan existing teams."""
        if self.instance is None:
            return
        if attrs.get('max_teams'):
            placed = self.instance.teams.filter(
                status__in=(TeamStatus.FORMING, TeamStatus.REGISTERED), is_waitlisted=False,
            ).count()
            if attrs['max_teams'] < placed:
                raise serializers.ValidationError({'max_teams': f'{placed} teams are already placed. Choose at least {placed}.'})
        if attrs.get('max_participants'):
            members = self.instance.memberships.filter(
                team__status__in=(TeamStatus.FORMING, TeamStatus.REGISTERED), team__is_waitlisted=False,
            ).count()
            if attrs['max_participants'] < members:
                raise serializers.ValidationError({'max_participants': f'{members} participants have already joined. Choose at least {members}.'})


# ---------------------------------------------------------------------------
# Problem statements
# ---------------------------------------------------------------------------

class ProblemStatementSerializer(serializers.ModelSerializer):
    team_count = serializers.SerializerMethodField()
    total_teams_count = serializers.SerializerMethodField()
    slots_left = serializers.SerializerMethodField()

    class Meta:
        model = ProblemStatement
        fields = [
            'id', 'code', 'title', 'description', 'domain', 'tags',
            'max_teams', 'is_active', 'order', 'team_count', 'total_teams_count', 'slots_left',
        ]
        # The ID is assigned by the application (ProblemStatementService), never typed by an admin.
        read_only_fields = ['code']

    def _count(self, obj):
        annotated = getattr(obj, 'active_team_count', None)
        if annotated is not None:
            return annotated
        return obj.teams.filter(status__in=(TeamStatus.FORMING, TeamStatus.REGISTERED)).count()

    def get_team_count(self, obj):
        return self._count(obj)

    def get_total_teams_count(self, obj):
        annotated = getattr(obj, 'total_team_count', None)
        if annotated is not None:
            return annotated
        return obj.teams.count()

    def get_slots_left(self, obj):
        if not obj.max_teams:
            return None
        return max(obj.max_teams - self._count(obj), 0)

    def validate_domain(self, value):
        value = ' '.join((value or '').split())
        if not value:
            raise serializers.ValidationError('Domain is required.')
        hackathon = self.context.get('hackathon')
        configured = (hackathon.problem_domains if hackathon else None) or []
        if configured:
            match = next((name for name in configured if name.lower() == value.lower()), None)
            if match is None:
                raise serializers.ValidationError("Pick one of this hackathon's domains, or add the domain to the list first.")
            return match
        return value

    def validate_description(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Description is required.')
        return value

    def validate_max_teams(self, value):
        if value is not None and value < 1:
            raise serializers.ValidationError('Must be at least 1, or blank for unlimited.')
        return value

    def validate_title(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Title is required.')
        return value

    def validate_tags(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list.')
        cleaned = []
        for tag in value:
            label = ' '.join(str(tag).split())
            if not label:
                continue
            if len(label) > 30:
                raise serializers.ValidationError('Each tag is limited to 30 characters.')
            if label.lower() not in {existing.lower() for existing in cleaned}:
                cleaned.append(label)
        if len(cleaned) > 10:
            raise serializers.ValidationError('At most 10 tags per statement.')
        return cleaned


class ProblemStatementBriefSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProblemStatement
        fields = ['id', 'code', 'title', 'domain']


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------

def _user_name(user):
    return f"{user.first_name} {user.last_name}".strip() or user.username or user.email


class TeamMemberSerializer(serializers.ModelSerializer):
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    name = serializers.SerializerMethodField()
    email = serializers.EmailField(source='user.email', read_only=True)
    club_id = serializers.CharField(source='user.club_id', read_only=True)
    # Only people on the same team ever receive this serializer, so a number is shared with teammates and nobody else.
    phone_number = serializers.CharField(source='user.phone_number', read_only=True, allow_null=True)

    class Meta:
        model = TeamMember
        fields = ['user_id', 'name', 'email', 'club_id', 'phone_number', 'role', 'joined_at']

    def get_name(self, obj):
        return _user_name(obj.user)


class AdminTeamMemberSerializer(TeamMemberSerializer):
    college = serializers.SerializerMethodField()
    branch = serializers.CharField(source='user.branch', read_only=True)
    year = serializers.IntegerField(source='user.year', read_only=True)
    roll_number = serializers.CharField(source='user.roll_number', read_only=True)

    class Meta(TeamMemberSerializer.Meta):
        fields = TeamMemberSerializer.Meta.fields + [
            'branch', 'year', 'roll_number', 'college', 'answers', 'rules_accepted_at',
        ]

    def get_college(self, obj):
        user = obj.user
        return user.college.name if user.college_id else (user.other_college_name or '')


class TeamInviteSerializer(serializers.ModelSerializer):
    team_id = serializers.IntegerField(source='team.id', read_only=True)
    team_name = serializers.CharField(source='team.name', read_only=True)
    hackathon_slug = serializers.CharField(source='hackathon.slug', read_only=True)
    hackathon_title = serializers.CharField(source='hackathon.title', read_only=True)
    invited_user = serializers.SerializerMethodField()
    invited_by_name = serializers.SerializerMethodField()
    problem_statement = ProblemStatementBriefSerializer(source='team.problem_statement', read_only=True)
    is_open_innovation = serializers.BooleanField(source='team.is_open_innovation', read_only=True)
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = TeamInvite
        fields = [
            'id', 'team_id', 'team_name', 'hackathon_slug', 'hackathon_title',
            'invited_user', 'invited_by_name', 'problem_statement', 'is_open_innovation', 'member_count',
            'status', 'created_at', 'responded_at',
        ]

    def get_invited_user(self, obj):
        u = obj.invited_user
        return {'id': u.id, 'name': _user_name(u), 'email': u.email}

    def get_invited_by_name(self, obj):
        return _user_name(obj.invited_by) if obj.invited_by else None

    def get_member_count(self, obj):
        return obj.team.memberships.count()


class TeamSerializer(serializers.ModelSerializer):
    """Participant-facing team view (members' contact details are not exposed)."""
    hackathon_slug = serializers.CharField(source='hackathon.slug', read_only=True)
    problem_statement = ProblemStatementBriefSerializer(read_only=True)
    open_innovation = serializers.SerializerMethodField()
    members = serializers.SerializerMethodField()
    pending_invites = serializers.SerializerMethodField()
    pending_email_invites = serializers.SerializerMethodField()
    leader_id = serializers.IntegerField(read_only=True)
    member_count = serializers.SerializerMethodField()

    member_serializer_class = TeamMemberSerializer

    class Meta:
        model = Team
        fields = [
            'id', 'name', 'hackathon_slug', 'status', 'is_waitlisted', 'status_reason', 'looking_for_members',
            'looking_for', 'problem_statement', 'open_innovation', 'leader_id',
            'members', 'member_count', 'pending_invites', 'pending_email_invites', 'created_at', 'updated_at',
        ]

    def get_open_innovation(self, obj):
        if not obj.is_open_innovation:
            return None
        return {
            'code': obj.open_innovation_code,
            'title': obj.custom_problem_title,
            'description': obj.custom_problem_description,
            'domain': obj.custom_problem_domain,
        }

    # These read through `.all()` and filter in Python so the caller's prefetch cache is used;
    # a fresh `.filter()` or `.select_related()` here would issue one query per team.
    def get_members(self, obj):
        return self.member_serializer_class(obj.memberships.all(), many=True).data

    def get_member_count(self, obj):
        return obj.memberships.count()

    def get_pending_email_invites(self, obj):
        return [
            {'id': invite.id, 'email': invite.email, 'created_at': invite.created_at}
            for invite in obj.email_invites.all() if invite.status == 'PENDING'
        ]

    def get_pending_invites(self, obj):
        invites = [invite for invite in obj.invites.all() if invite.status == InviteStatus.PENDING]
        for invite in invites:
            # Same team, already loaded: point at it so the invite's member count reuses its prefetch.
            invite.team = obj
        return TeamInviteSerializer(invites, many=True).data


class RoundEntryBriefSerializer(serializers.ModelSerializer):
    round_id = serializers.IntegerField(source='round.id', read_only=True)
    round_name = serializers.CharField(source='round.name', read_only=True)
    round_order = serializers.IntegerField(source='round.order', read_only=True)
    has_details = serializers.SerializerMethodField()

    class Meta:
        model = RoundEntry
        fields = ['id', 'round_id', 'round_name', 'round_order', 'status', 'feedback', 'admin_notes',
                  'decided_at', 'has_details']

    def get_has_details(self, obj):
        return obj.details_response_id is not None


class AdminTeamSerializer(TeamSerializer):
    member_serializer_class = AdminTeamMemberSerializer
    round_entries = serializers.SerializerMethodField()
    leader_email = serializers.EmailField(source='leader.email', read_only=True)

    class Meta(TeamSerializer.Meta):
        fields = TeamSerializer.Meta.fields + ['leader_email', 'round_entries']

    def get_round_entries(self, obj):
        return RoundEntryBriefSerializer(obj.round_entries.all(), many=True).data


# ---------------------------------------------------------------------------
# Rounds
# ---------------------------------------------------------------------------

class RoundSerializer(serializers.ModelSerializer):
    details_form_slug = serializers.CharField(source='details_form.slug', read_only=True)
    details_form_title = serializers.CharField(source='details_form.title', read_only=True)
    entry_counts = serializers.SerializerMethodField()
    effective_status = serializers.SerializerMethodField()
    linked_to_ideas = serializers.SerializerMethodField()

    class Meta:
        model = Round
        fields = [
            'id', 'order', 'name', 'kind', 'shortlist_limit', 'description', 'starts_at', 'ends_at', 'status', 'effective_status',
            'details_form', 'details_form_slug', 'details_form_title',
            'results_published', 'evaluation_mode', 'evaluation_status', 'entry_counts', 'linked_to_ideas', 'created_at', 'updated_at',
        ]
        read_only_fields = ['results_published', 'evaluation_mode', 'evaluation_status']
        extra_kwargs = {'order': {'required': False}}

    def get_linked_to_ideas(self, obj) -> bool:
        """Idea reviews set this round's results (``Hackathon.idea_round``)."""
        return obj.hackathon.idea_round_id == obj.pk

    def get_entry_counts(self, obj):
        counts = {status_value: 0 for status_value in EntryStatus.values}
        from . import cohorts
        # A withdrawn or disqualified team's entry is not counted, as round judging leaves it out too.
        totals = cohorts.not_removed(obj.entries.all()).aggregate(
            total=Count('id'),
            details_submitted=Count('id', filter=Q(details_response__isnull=False)),
            **{status_value: Count('id', filter=Q(status=status_value)) for status_value in EntryStatus.values},
        )
        for status_value in EntryStatus.values:
            counts[status_value] = totals[status_value]
        counts['total'] = totals['total']
        counts['details_submitted'] = totals['details_submitted']
        next_round = obj.hackathon.rounds.filter(order__gt=obj.order).order_by('order').first()
        if next_round:
            counts['next_round_id'] = next_round.id
            counts['next_round_name'] = next_round.name
            counts['promoted_to_next'] = next_round.entries.filter(
                team_id__in=obj.entries.filter(status=EntryStatus.SHORTLISTED).values('team_id'),
            ).count()
        else:
            counts['next_round_id'] = None
            counts['next_round_name'] = None
            counts['promoted_to_next'] = 0
        return counts

    def validate_name(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Round name is required.')
        return value

    def get_effective_status(self, obj):
        from .services import effective_round_status
        return effective_round_status(obj)

    def validate_shortlist_limit(self, value):
        if value is not None and value < 1:
            raise serializers.ValidationError('Must be 1 or more, or left blank.')
        return value

    def validate_order(self, value):
        hackathon = self.context['hackathon']
        qs = hackathon.rounds.filter(order=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Another round already uses this position.')
        return value

    def validate(self, attrs):
        starts = attrs.get('starts_at', getattr(self.instance, 'starts_at', None))
        ends = attrs.get('ends_at', getattr(self.instance, 'ends_at', None))
        if starts and ends and ends <= starts:
            raise serializers.ValidationError({'ends_at': 'Must be after the start time.'})
        return attrs


STAGE_PUBLIC_FIELDS = [
    'id', 'order', 'title', 'description', 'starts_at', 'ends_at', 'badge', 'location',
    'tone', 'marker', 'icon', 'link_label', 'link_url',
]


class PublicStageSerializer(serializers.ModelSerializer):
    """What the public hackathon page shows for a stage: nothing about teams, results or forms."""

    class Meta:
        model = HackathonStage
        fields = STAGE_PUBLIC_FIELDS
        read_only_fields = STAGE_PUBLIC_FIELDS


class AdminStageSerializer(serializers.ModelSerializer):
    source_round_name = serializers.CharField(source='source_round.name', read_only=True)

    class Meta:
        model = HackathonStage
        fields = STAGE_PUBLIC_FIELDS + ['is_visible', 'source_round', 'source_round_name', 'created_at', 'updated_at']
        read_only_fields = ['id', 'order', 'source_round', 'created_at', 'updated_at']
        extra_kwargs = {'title': {'required': True}}

    def validate_title(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('A stage needs a title.')
        return value

    def validate_description(self, value):
        if len(value or '') > 5000:
            raise serializers.ValidationError('The description is limited to 5000 characters.')
        return (value or '').strip()

    def validate(self, attrs):
        starts = attrs.get('starts_at', getattr(self.instance, 'starts_at', None))
        ends = attrs.get('ends_at', getattr(self.instance, 'ends_at', None))
        if starts and ends and ends <= starts:
            raise serializers.ValidationError({'ends_at': 'Must be after the start time.'})
        url = attrs.get('link_url', getattr(self.instance, 'link_url', ''))
        label = attrs.get('link_label', getattr(self.instance, 'link_label', ''))
        if url and not url.lower().startswith(('http://', 'https://')):
            raise serializers.ValidationError({'link_url': 'Use a full http(s) link.'})
        if url and not label.strip():
            raise serializers.ValidationError({'link_label': 'Give the button a label.'})
        if label.strip() and not url:
            raise serializers.ValidationError({'link_url': 'A button needs a link.'})
        return attrs


class AdminRoundEntrySerializer(serializers.ModelSerializer):
    team_id = serializers.IntegerField(source='team.id', read_only=True)
    team_name = serializers.CharField(source='team.name', read_only=True)
    team_status = serializers.CharField(source='team.status', read_only=True)
    leader_email = serializers.EmailField(source='team.leader.email', read_only=True)
    member_count = serializers.SerializerMethodField()
    problem_statement = ProblemStatementBriefSerializer(source='team.problem_statement', read_only=True)
    problem_code = serializers.SerializerMethodField()
    decided_by_name = serializers.SerializerMethodField()
    details_response_id = serializers.IntegerField(read_only=True)
    is_promoted_to_next = serializers.SerializerMethodField()
    idea_status = serializers.SerializerMethodField()
    idea_score = serializers.SerializerMethodField()
    has_project = serializers.SerializerMethodField()
    project_score = serializers.SerializerMethodField()
    checked_in = serializers.SerializerMethodField()

    class Meta:
        model = RoundEntry
        fields = [
            'id', 'team_id', 'team_name', 'team_status', 'leader_email', 'member_count',
            'problem_statement', 'problem_code', 'status', 'admin_notes', 'feedback',
            'decided_by_name', 'decided_at', 'details_response_id', 'is_promoted_to_next',
            'idea_status', 'idea_score', 'has_project', 'project_score', 'checked_in',
        ]

    @staticmethod
    def _one(team, name):
        return getattr(team, name) if hasattr(team, name) else None

    def get_idea_status(self, obj):
        idea = self._one(obj.team, 'idea')
        return idea.status if idea else None

    def get_idea_score(self, obj):
        idea = self._one(obj.team, 'idea')
        return idea.score if idea and idea.review_count else None

    def get_has_project(self, obj):
        return self._one(obj.team, 'submission') is not None

    def get_project_score(self, obj):
        project = self._one(obj.team, 'submission')
        return project.score if project and project.review_count else None

    def get_checked_in(self, obj):
        annotated = getattr(obj, 'checked_in_total', None)
        return int(annotated) if annotated is not None else obj.team.check_ins.filter(session__is_main=True).count()

    def get_member_count(self, obj):
        annotated = getattr(obj, 'member_total', None)
        return annotated if annotated is not None else obj.team.memberships.count()

    def get_problem_code(self, obj):
        team = obj.team
        if team.problem_statement_id:
            return team.problem_statement.code
        return team.open_innovation_code if team.is_open_innovation else None

    def get_decided_by_name(self, obj):
        return _user_name(obj.decided_by) if obj.decided_by else None

    def get_is_promoted_to_next(self, obj):
        if obj.status != EntryStatus.SHORTLISTED:
            return False
        annotated = getattr(obj, 'promoted_total', None)
        if annotated is not None:
            return bool(annotated)
        next_round = obj.round.hackathon.rounds.filter(order__gt=obj.round.order).order_by('order').first()
        if not next_round:
            return False
        return next_round.entries.filter(team_id=obj.team_id).exists()


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------

class HackathonAnnouncementSerializer(serializers.ModelSerializer):
    """Participant/public view - no audience internals beyond a label."""
    audience_label = serializers.CharField(source='get_audience_display', read_only=True)
    round_name = serializers.CharField(source='round.name', read_only=True)

    class Meta:
        model = HackathonAnnouncement
        fields = ['id', 'title', 'message', 'type', 'audience', 'audience_label', 'round_name', 'publish_at', 'created_at']


class AdminHackathonAnnouncementSerializer(serializers.ModelSerializer):
    audience_label = serializers.CharField(source='get_audience_display', read_only=True)
    round_name = serializers.CharField(source='round.name', read_only=True)
    target_teams = serializers.PrimaryKeyRelatedField(many=True, read_only=True)
    target_team_names = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = HackathonAnnouncement
        fields = [
            'id', 'title', 'message', 'type', 'audience', 'audience_label', 'round', 'round_name',
            'target_teams', 'target_team_names', 'is_active', 'publish_at', 'expires_at',
            'send_email', 'emailed_at', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['emailed_at']

    def get_target_team_names(self, obj):
        return list(obj.target_teams.values_list('name', flat=True))

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by) if obj.created_by else None

    def validate_title(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Title is required.')
        return value

    def validate_message(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Message is required.')
        return value

    def validate_round(self, value):
        if value is not None and value.hackathon_id != self.context['hackathon'].id:
            raise serializers.ValidationError('That round belongs to another hackathon.')
        return value

    def validate(self, attrs):
        publish_at = attrs.get('publish_at', getattr(self.instance, 'publish_at', None))
        expires_at = attrs.get('expires_at', getattr(self.instance, 'expires_at', None))
        if publish_at and expires_at and expires_at <= publish_at:
            raise serializers.ValidationError({'expires_at': 'Must be after the publish time.'})
        audience = attrs.get('audience', getattr(self.instance, 'audience', AnnouncementAudience.PUBLIC))
        if audience not in (AnnouncementAudience.ROUND_ALL, AnnouncementAudience.ROUND_SHORTLISTED, AnnouncementAudience.ROUND_REJECTED):
            attrs['round'] = None
        return attrs


class SubmissionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Submission
        fields = '__all__'
        # score / review_count come only from judges' reviews; leaving them writable would let a
        # team grade itself. Submissions made through this legacy endpoint skip the submission window,
        # so the app uses /{slug}/my-submission/ instead.
        read_only_fields = ['score', 'review_count', 'submitted_by']

    def validate_team(self, team):
        if self.instance is not None and team != self.instance.team:
            raise serializers.ValidationError('A submission cannot be moved to another team.')
        return team
