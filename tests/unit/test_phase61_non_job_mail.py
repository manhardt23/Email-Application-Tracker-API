"""Obvious non-job mail is not an application. ATS interviews stay in."""

import pytest

from app.email_client.application_signals import (
    infer_stage,
    is_non_job_noise,
    reconcile_classification,
)
from app.email_client.quick_filter import quick_filter
from app.llm.base import EmailClassification
from app.services.email_service import EmailData

PROMO = (
    "deals@shop.example",
    "This weekend only",
    "Shop now and take 40% off with promo code WEEKEND. Free shipping on every gift card.",
)
NEWSLETTER = (
    "news@letters.example",
    "TLDR",
    "TLDR newsletter: five links worth reading. View in your browser.",
)
SECURITY = (
    "no-reply@accounts.example",
    "Security alert",
    "New sign-in to your account. If this was not you, reset your password.",
)
BILLING = (
    "statements@loans.example",
    "Your statement is ready",
    "Your student loan statement is available. Amount due is listed on the statement.",
)
JOB_ALERT = (
    "jobs-noreply@linkedin.com",
    "Job alert",
    "12 new jobs near you. Jobs you might like based on your profile.",
)
LENSA = (
    "alerts@mail.lensa.com",
    "New roles",
    "A few new roles were posted today.",
)
ASHBY_REMINDER = (
    "notifications@ashbyhq.com",
    "Reminder: your interview",
    "Reminder: your interview with Northwind Traders is tomorrow. "
    "Unsubscribe from Ashby notifications.",
)
GREENHOUSE_INVITE = (
    "notifications@greenhouse.io",
    "Next step",
    "We would like to schedule an interview for the analyst role.",
)
WEBEX = (
    "noreply@webex.example",
    "Network Technician interview",
    "You are invited to a Webex meeting for the Network Technician interview.",
)


def _model(is_application: bool, stage: str | None = None) -> EmailClassification:
    return EmailClassification(
        is_application=is_application,
        company="Example Co",
        position="Analyst",
        stage=stage,
        confidence="high",
    )


class TestNonJobSamples:
    @pytest.mark.parametrize(
        ("sender", "subject", "body"),
        [PROMO, NEWSLETTER, SECURITY, BILLING, JOB_ALERT, LENSA],
    )
    def test_obvious_non_job_mail_is_skipped(self, sender: str, subject: str, body: str):
        assert quick_filter(sender, subject, body) is False
        assert is_non_job_noise(sender, subject, body) is True

    @pytest.mark.parametrize(
        ("sender", "subject", "body"),
        [PROMO, NEWSLETTER, SECURITY, BILLING, JOB_ALERT],
    )
    def test_a_model_yes_does_not_keep_obvious_non_job_mail(
        self, sender: str, subject: str, body: str
    ):
        overridden = reconcile_classification(sender, subject, body, _model(True, "applied"))
        assert overridden is not None
        assert overridden.is_application is False
        assert overridden.confidence == "medium"

        email = EmailData(
            message_id="<noise@example>",
            uid="noise",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        assert email.classify(_Scripted(_model(True, "applied"))) is False
        assert email.is_application is False
        assert email.confidence == "medium"


class TestJobMailStays:
    @pytest.mark.parametrize(
        ("sender", "subject", "body"),
        [ASHBY_REMINDER, GREENHOUSE_INVITE, WEBEX],
    )
    def test_ats_and_meeting_interviews_stay_job_related(
        self, sender: str, subject: str, body: str
    ):
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        email = EmailData(
            message_id="<interview@example>",
            uid="interview",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        assert email.classify(_Scripted(_model(False))) is True
        assert email.is_application is True
        assert email.stage == "interview"

    def test_a_plain_offer_is_not_skipped_before_classification(self):
        sender = "hr@acme.com"
        subject = "Congratulations"
        body = (
            "We are pleased to offer you the Software Engineer role at Acme. "
            "Please review the attached documents."
        )
        assert infer_stage(subject, body) == "offer"
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        email = EmailData(
            message_id="<offer@example>",
            uid="offer",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        refused = _Scripted(_model(False))
        assert email.classify(refused) is True
        assert email.is_application is True
        assert email.stage == "offer"
        assert refused.calls == 1

    def test_offering_you_the_role_is_an_offer(self):
        sender = "hr@acme.com"
        subject = "Decision"
        body = "We are offering you the Software Engineer role at Acme."
        assert infer_stage(subject, body) == "offer"
        assert quick_filter(sender, subject, body) is True

    def test_your_offer_attached_is_not_skipped_before_classification(self):
        sender = "hr@acme.com"
        subject = "Offer"
        body = "Your offer is attached. Please review and sign your offer."
        assert infer_stage(subject, body) == "offer"
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        email = EmailData(
            message_id="<offer-attached@example>",
            uid="offer-attached",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        refused = _Scripted(_model(False))
        assert email.classify(refused) is True
        assert email.is_application is True
        assert email.stage == "offer"

    def test_pleased_to_offer_an_opportunity_is_an_offer(self):
        sender = "hr@acme.com"
        subject = "Congratulations"
        body = "We are pleased to offer you a full-time Software Engineer opportunity at Acme."
        assert infer_stage(subject, body) == "offer"
        assert quick_filter(sender, subject, body) is True

    @pytest.mark.parametrize(
        ("sender", "subject", "body"),
        [
            (
                "bank@northwind.example",
                "Account update",
                "You have a special financing offer on your card.",
            ),
            (
                "deals@shop.example",
                "Members",
                "Exclusive offer for members this week.",
            ),
            (
                "news@letters.example",
                "This week",
                "Here is what we offer this month: events and product notes.",
            ),
            (
                "sales@vendor.example",
                "Quote",
                "Please review our formal offer for the annual plan.",
            ),
            (
                "sales@vendor.example",
                "Hello",
                "We are pleased to offer you a discount on our platform.",
            ),
            (
                "jobs@board.example",
                "Open role",
                "We can offer you a role if you apply today.",
            ),
            (
                "deals@shop.com",
                "Limited time offer",
                "50% off this weekend only. Special offer for subscribers.",
            ),
            (
                "deals@shop.example",
                "Your offer",
                "Your offer expires tonight. Shop now.",
            ),
            (
                "bank@northwind.example",
                "Account",
                "Your offer is ready. Special financing offer on your card.",
            ),
        ],
    )
    def test_promo_and_false_offer_wording_is_not_a_forced_offer(
        self, sender: str, subject: str, body: str
    ):
        assert infer_stage(subject, body) is None
        email = EmailData(
            message_id="<promo@example>",
            uid="promo",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        refused = _Scripted(_model(False))
        assert email.classify(refused) is False
        assert email.is_application is False
        assert email.stage != "offer"
        if sender.startswith("jobs@"):
            # A job ad may reach the model. It must not be forced to offer.
            assert refused.calls in {0, 1}
        else:
            assert quick_filter(sender, subject, body) is False
            assert refused.calls == 0

    def test_confirmation_with_a_marketing_footer_stays_an_application(self):
        sender = "talent@northwind.example"
        subject = "Application received"
        body = (
            "Thank you for applying. We received your application. "
            "Unsubscribe from this newsletter. Shop now."
        )
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True

    def test_security_wording_does_not_drop_an_interview(self):
        sender = "talent@northwind.example"
        subject = "Security engineer interview"
        body = "Your interview for the security engineer role is tomorrow."
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True

    def test_browser_footer_does_not_drop_job_correspondence(self):
        sender = "recruiter@northwind.example"
        subject = "Next steps"
        body = (
            "Following up on our interview. Next steps: please send your resume. "
            "View in your browser if the formatting looks off."
        )
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        kept = reconcile_classification(sender, subject, body, _model(True, "interview"))
        assert kept is not None
        assert kept.is_application is True

    def test_apply_now_footer_does_not_drop_job_correspondence(self):
        sender = "recruiter@northwind.example"
        subject = "Next steps"
        body = (
            "Following up on our conversation. Next steps: please send your resume. "
            "Apply now if you want to see other roles."
        )
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True

    def test_open_position_wording_does_not_drop_job_correspondence(self):
        sender = "recruiter@northwind.example"
        subject = "Next steps"
        body = "Next steps for the open position: please send your resume by Friday."
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True

    def test_apply_now_does_not_turn_a_job_ad_into_a_confirmation(self):
        sender = "jobs@board.example"
        subject = "A role you may like"
        body = "Thank you for your interest in the open position. Apply now."
        assert infer_stage(subject, body) is None
        assert quick_filter(sender, subject, body) is False

    def test_apply_now_with_only_a_resume_line_stays_not_relevant(self):
        sender = "jobs@board.example"
        samples = (
            ("Software Engineer", "Apply now. Please send your resume."),
            ("Designer", "The open position is listed below. Please send your resume."),
        )
        for subject, body in samples:
            assert is_non_job_noise(sender, subject, body) is True
            assert quick_filter(sender, subject, body) is False
            overridden = reconcile_classification(
                sender, subject, body, _model(True, "applied")
            )
            assert overridden is not None
            assert overridden.is_application is False
            assert overridden.confidence == "medium"

    def test_meeting_invite_stays_an_interview_when_the_note_names_the_open_position(self):
        sender = "noreply@webex.example"
        subject = "Network Technician interview"
        body = (
            "You are invited to a Webex meeting for the Network Technician interview. "
            "Open position details attached."
        )
        assert infer_stage(subject, body) == "interview"
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        email = EmailData(
            message_id="<webex-open-position@example>",
            uid="webex-open",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        assert email.classify(_Scripted(_model(False))) is True
        assert email.is_application is True
        assert email.stage == "interview"

    def test_ats_zoom_note_stays_an_interview_when_it_names_the_open_position(self):
        sender = "notifications@greenhouse.io"
        subject = "Availability"
        body = "Please use this Zoom link regarding the open position. Tuesday 2pm."
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        kept = reconcile_classification(sender, subject, body, _model(False))
        assert kept is not None
        assert kept.is_application is True
        assert kept.stage == "interview"

    def test_interview_zoom_link_stays_an_interview_when_the_note_names_the_open_position(self):
        sender = "notifications@greenhouse.io"
        subject = "Interview"
        body = "Please use this Zoom link regarding the open position."
        assert infer_stage(subject, body) == "interview"
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        email = EmailData(
            message_id="<zoom-link-open-position@example>",
            uid="zoom-link-open",
            sender=sender,
            subject=subject,
            date=None,
            body=body,
        )
        refused = _Scripted(_model(False))
        assert email.classify(refused) is True
        assert email.is_application is True
        assert email.stage == "interview"

    def test_ats_zoom_link_without_a_clock_time_stays_an_interview(self):
        sender = "notifications@greenhouse.io"
        subject = "Update"
        body = "Please use this Zoom link regarding the open position."
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True
        kept = reconcile_classification(sender, subject, body, _model(False))
        assert kept is not None
        assert kept.is_application is True
        assert kept.stage == "interview"

    def test_invited_to_apply_is_still_a_job_ad(self):
        sender = "jobs@board.example"
        subject = "You're invited"
        body = (
            "You are invited to apply now. We have open positions. "
            "Our interview process takes two weeks."
        )
        assert infer_stage(subject, body) is None
        assert is_non_job_noise(sender, subject, body) is True
        assert quick_filter(sender, subject, body) is False

    def test_teams_invite_stays_an_interview_when_the_note_names_the_open_position(self):
        sender = "recruiter@northwind.example"
        subject = "Network Technician interview"
        body = (
            "You are invited to a Teams meeting for the Network Technician interview. "
            "Open position details attached."
        )
        assert infer_stage(subject, body) == "interview"
        assert is_non_job_noise(sender, subject, body) is False
        assert quick_filter(sender, subject, body) is True

    def test_webinar_with_a_zoom_link_and_apply_now_stays_not_relevant(self):
        sender = "events@acme.example"
        subject = "Recruiting webinar"
        body = (
            "You are invited to our recruiting webinar. Join this Zoom meeting. "
            "Learn about the interview process. Apply now."
        )
        assert infer_stage(subject, body) is None
        assert is_non_job_noise(sender, subject, body) is True
        assert quick_filter(sender, subject, body) is False
        overridden = reconcile_classification(sender, subject, body, _model(True, "interview"))
        assert overridden is not None
        assert overridden.is_application is False
        assert overridden.confidence == "medium"

    def test_info_session_with_a_zoom_link_and_apply_now_stays_not_relevant(self):
        sender = "campus@acme.example"
        subject = "Virtual info session"
        body = (
            "You are invited to a virtual info session on Zoom. "
            "Our interview process starts next week. Apply now for the open position."
        )
        assert infer_stage(subject, body) is None
        assert is_non_job_noise(sender, subject, body) is True
        assert quick_filter(sender, subject, body) is False
        overridden = reconcile_classification(sender, subject, body, _model(True, "interview"))
        assert overridden is not None
        assert overridden.is_application is False
        assert overridden.confidence == "medium"

    def test_career_fair_with_a_teams_link_and_apply_now_stays_not_relevant(self):
        sender = "careers@acme.example"
        subject = "Career fair"
        body = (
            "Please join this Microsoft Teams meeting. Interview tips from our recruiters. "
            "Open positions. Apply now."
        )
        assert infer_stage(subject, body) is None
        assert is_non_job_noise(sender, subject, body) is True
        assert quick_filter(sender, subject, body) is False
        overridden = reconcile_classification(sender, subject, body, _model(True, "interview"))
        assert overridden is not None
        assert overridden.is_application is False
        assert overridden.confidence == "medium"

    def test_interview_process_and_tips_with_a_meeting_link_stay_not_relevant(self):
        sender = "events@acme.example"
        samples = (
            (
                "Join us",
                "Please join this Zoom meeting. Learn about the interview process. Apply now.",
            ),
            (
                "Join us",
                "Please join this Microsoft Teams meeting. Interview tips. Open positions.",
            ),
        )
        for subject, body in samples:
            assert infer_stage(subject, body) is None
            assert is_non_job_noise(sender, subject, body) is True
            assert quick_filter(sender, subject, body) is False

    def test_ats_posting_with_zoom_or_interview_wording_stays_not_relevant(self):
        samples = (
            (
                "notifications@greenhouse.io",
                "Open roles",
                "Open positions. Apply now. Our interview process takes two weeks.",
            ),
            (
                "jobs@greenhouse.io",
                "New role",
                "Apply now. Please send your resume. Zoom interviews available.",
            ),
        )
        for sender, subject, body in samples:
            assert is_non_job_noise(sender, subject, body) is True
            assert quick_filter(sender, subject, body) is False
            overridden = reconcile_classification(
                sender, subject, body, _model(True, "interview")
            )
            assert overridden is not None
            assert overridden.is_application is False
            assert overridden.confidence == "medium"


class _Scripted:
    def __init__(self, result: EmailClassification | None) -> None:
        self.result = result
        self.provider_name = "scripted"
        self.calls = 0

    def classify_email(self, sender: str, subject: str, body: str) -> EmailClassification | None:
        self.calls += 1
        return self.result
