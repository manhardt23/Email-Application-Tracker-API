"""Rules for what counts as a job-application email.

The LLM still classifies anything :func:`should_classify` lets through.
These patterns only do two narrower jobs:

- Pass real application mail (confirmation, rejection, interview, offer,
  assessment) that the keyword gate used to drop.
- Override the model when the wording is unambiguous, and refuse job
  alerts and newsletters the model sometimes accepts.

Ordinary marketing, newsletters, account or security notices, billing
statements, and job-alert digests stay out. A footer that says "apply now"
does not cancel a real confirmation, rejection, or next-steps note. The
same words, with no next-steps line and no lifecycle stage, are a job ad
and stay out. Interview invites and reminders from ATS vendors stay
job-related. A meeting invite tied to an interview stays job-related when
it names Zoom, Webex, Teams, Microsoft Teams, Google Meet, or a meeting
id, even if the same note also says "open position" or "apply now".
Webinars, info sessions, career fairs, and notes whose only interview
wording is "interview process" or "interview tips" stay out. An ATS note
overrides that footer skip only when it names a meeting tool and a
scheduling cue.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from app.llm.base import EmailClassification
from app.llm.normalization import canonicalize_stage, clean_optional_text

logger = logging.getLogger(__name__)

# Job-alert boards. Mail from these is not an application unless the wording
# is an explicit lifecycle signal (confirmation, rejection, interview, offer).
ALERT_BOARD_DOMAINS = (
    "indeed.com",
    "indeedmail.com",
    "indeedemail.com",
    "indeedapply.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoormail.com",
    "ziprecruiter.com",
    "ziprecruiteremail.com",
    "monster.com",
    "careerbuilder.com",
    "dice.com",
    "simplyhired.com",
    "snagajob.com",
    "naukri.com",
    "shine.com",
    "lensa.com",
)

# Applicant-tracking vendors. An interview invite or reminder from these stays
# job-related. A bare alert with no lifecycle wording does not.
ATS_DOMAINS = (
    "jobvite.com",
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "workday.com",
    "myworkday.com",
    "myworkdayjobs.com",
    "icims.com",
    "smartrecruiters.com",
    "ashbyhq.com",
    "recruitee.com",
    "bamboohr.com",
    "successfactors.com",
    "taleo.net",
    "workable.com",
)

# Sender domains that mostly send alerts. Real application mail from these
# still passes when the wording is an explicit lifecycle signal.
JOB_BOARD_DOMAINS = ALERT_BOARD_DOMAINS + ATS_DOMAINS

_LIFECYCLE_STAGES = {"applied", "rejected", "interview", "offer", "assessment"}
_STAGE_RANK = {
    "other": 0,
    "applied": 1,
    "assessment": 2,
    "interview": 3,
    "offer": 4,
    "rejected": 5,
}

# Digests and marketing. These veto weak mentions ("you applied", "your
# interest") but not a direct confirmation, rejection, interview, or offer.
_DIGEST_PATTERNS = (
    r"\bnew jobs (?:for you|matching|available)\b",
    r"\b(?:job|jobs) (?:alert|alerts|digest|recommendations?)\b",
    r"\bjobs you might (?:like|be interested)\b",
    r"\brecommended jobs\b",
    r"\bsimilar (?:positions|jobs|roles)\b",
    r"\b(?:weekly|daily) (?:job )?digest\b",
    r"\bnewsletter\b",
    r"\blimited[- ]time offer\b",
    r"\bspecial offer\b",
    r"\b\d+% off\b",
    r"\bpeople you may know\b",
    r"\bconnection request\b",
    r"\bbased on your (?:application|profile|activity|search)\b",
    r"\bnew role available\b",
    r"\binterview with (?:our )?(?:ceo|founder|cto)\b",
    r"\bresume your (?:subscription|membership|trial)\b",
    r"\bwe(?:'re| are) hiring\b",
    r"\bjoin our team\b",
    r"\bnew (?:job )?openings?\b",
    r"\bcareer opportunities\b",
    r"\blooking for (?:an? )?(?:software )?engineers?\b",
    r"\b\d+\s+new jobs\b",
    r"\bjobs near you\b",
    r"\bjobs in your area\b",
    r"\btldr\b",
    r"\bshop now\b",
    r"\bpromo code\b",
    r"\bcoupon\b",
    r"\bfree shipping\b",
    r"\bgift card\b",
    r"\bflash sale\b",
    r"\brewards points\b",
    r"\bkeep your streak\b",
    r"\b\d+[- ]day streak\b",
    r"\bweekly ad\b",
    r"\bexclusive deal\b",
    r"\border has shipped\b",
    r"\border is on the way\b",
)

# Career-site footers. "Apply now" and "the open position" show up under a
# real next-steps note, so they are not digest rules. They still veto a weak
# applied line, a soft rejection, and a meeting-invite interview that does
# not name a meeting tool. With no next-steps line and no lifecycle stage,
# the message is a job ad and is skipped, even when it also says "send your
# resume". A webinar, info session, or career fair is still a skip.
_FOOTER_PATTERNS = (
    r"\bapply now\b",
    r"\bopen positions?\b",
)

# Account and sign-in notices. These are not applications. A message that
# also has an explicit lifecycle signal is handled before these run.
_SECURITY_PATTERNS = (
    r"\bsecurity alert\b",
    r"\bnew sign[- ]in\b",
    r"\bsign[- ]in (?:attempt|from)\b",
    r"\bpassword (?:was |has been )?(?:reset|changed)\b",
    r"\bverify your (?:email )?account\b",
    r"\b2[- ]step verification\b",
    r"\btwo[- ]step verification\b",
    r"\bsuspicious (?:sign[- ]in|activity|login)\b",
    r"\bunusual (?:sign[- ]in|activity)\b",
    r"\baccount (?:security|recovery) (?:alert|notice)\b",
)

# Bills and statements. "Offer" and "application" in a loan or utility
# notice are not a job.
_BILLING_PATTERNS = (
    r"\b(?:billing|account|monthly|loan) statement\b",
    r"\bstudent loan\b",
    r"\bpayment (?:is )?due\b",
    r"\bamount due\b",
    r"\byour bill (?:is|for)\b",
    r"\bbill is ready\b",
    r"\bstatement is (?:ready|available)\b",
)

# A calendar or meeting invite that names an interview. Newsletters are
# excluded by the caller; "interview with our CEO" is a digest, not this.
_MEETING_INVITE_PATTERNS = (
    r"\byou(?:'re| are) invited\b",
    r"\binvitation:\s",
    r"\bplease join\b",
    r"\bjoin (?:the |your |a |this )?(?:webex|zoom|teams|google meet|meeting)\b",
    r"\b(?:webex|zoom|google meet|(?:microsoft )?teams) meeting\b",
    r"\b(?:webex|zoom|google meet|(?:microsoft )?teams) link\b",
    r"\bmeeting (?:id|link|password|invite)\b",
)

_REJECT_ALWAYS = (
    r"\bregret to inform\b",
    r"\bwe regret\b.{0,40}\b(?:to inform|that we)\b",
    r"\b(?:pursue|pursuing) other candidates\b",
    r"\bmoving forward with other candidates\b",
    r"\byou were not selected\b",
    r"\bnot selected for (?:the |this )?(?:role|position|job|application)\b",
    r"\bnot (?:be )?moving forward with your (?:application|candidacy)\b",
    r"\b(?:will not|won't|wont) be proceeding with your application\b",
    r"\bapplication (?:was|has been) (?:unsuccessful|rejected|declined)\b",
    r"\b(?:have )?decided to (?:pursue|go with|move forward with) "
    r"(?:other|another) (?:candidates|applicants)\b",
    r"\b(?:chosen|chose) (?:to )?(?:move forward with|pursue) "
    r"(?:another|other) (?:candidates|applicants)\b",
    r"\bthe position you applied for has been filled\b",
    r"\bunfortunately\b.{0,80}\bnot (?:be )?moving forward\b",
    r"\b(?:will not|won't|wont) be moving forward\b",
)

# Needs a job word, and a digest/newsletter vetoes these. Bare "not selected"
# or "position has been filled" shows up in career advice and closed-role alerts.
_REJECT_WITH_CONTEXT = (
    r"\bnot (?:be )?moving forward\b",
    r"\b(?:will not|won't|wont) be (?:proceeding|progressing)\b",
    r"\bdecid(?:ed|ing) not to (?:move forward|proceed|continue)\b",
    r"\bnot selected\b",
    r"\bno longer (?:being )?considered\b",
    r"\bposition has been filled\b",
    r"\bafter careful (?:consideration|review)\b.{0,80}\b(?:not|unable|decline|regret)\b",
)

_OFFER = (
    r"\boffer of employment\b",
    r"\boffer letter\b",
    r"\bjob offer\b",
    r"\b(?:extend|extending) (?:you )?an offer\b",
    r"\b(?:pleased|happy|excited) to (?:extend|make) (?:you )?an offer\b",
    # Plain employment offers name the role. The same verbs show up in
    # discounts, sales quotes, and bank mail when no role is named.
    r"\b(?:pleased|happy|delighted|excited|glad) to offer you\b.{0,80}\b"
    r"(?:role|position|job|opportunity)\b",
    r"\b(?:would like|want) to offer you\b.{0,80}\b(?:role|position|job|opportunity)\b",
    r"\boffering you\b.{0,80}\b(?:role|position|job|opportunity)\b",
    r"\b(?:like|want) to make you an offer\b.{0,80}\b(?:role|position|job|employment)\b",
    r"\bformal offer\b.{0,60}\b(?:role|position|job|employment)\b",
    r"\bverbal offer\b",
    r"\bwritten offer\b",
    r"\boffer for the (?:role|position)\b",
    # "Your offer is attached" and "sign your offer" are employment offers.
    # Bare "your offer is ready" still needs one of those job cues, so a
    # bank or store note is not forced to offer.
    r"\b(?:sign|review) your offer\b",
    r"\byour offer\b.{0,40}\b(?:attached|role|position|job|employment)\b",
    r"\boffer is attached\b",
    r"\bcongratulations\b.{0,80}\b"
    r"(?:an offer|your offer|the offer|offer of|offer letter|job offer)\b",
)

_ASSESSMENT = (
    r"\bcoding (?:challenge|assessment|test|exercise)\b",
    r"\btake[- ]home (?:assignment|assessment|test|exercise|project)\b",
    r"\b(?:online|skills|technical) assessment\b",
    r"\bcomplete (?:the |this |your )?(?:assessment|coding challenge|technical assessment)\b",
    r"\b(?:hackerrank|codility|codesignal|testgorilla) (?:assessment|test|challenge|invitation)\b",
    r"\binvit\w* (?:you )?to (?:take|complete)\b.{0,50}\b"
    r"(?:assessment|challenge|hackerrank|codility)\b",
)

_INTERVIEW = (
    r"\binterview invitation\b",
    r"\binvitation to interview\b",
    r"\binvit\w* you to (?:an |a )?(?:(?:phone|video|virtual|onsite|on-site) )?interview\b",
    r"\b(?:please )?(?:schedule|book|confirm) your interview\b",
    r"\byour interview (?:is |has been )?(?:confirmed|scheduled)\b",
    r"\bconfirm(?:ing)? your interview\b",
    r"\byour interview\b",
    r"\b(?:phone|video|virtual|onsite|on-site) interview\b",
    r"\bwe(?:'d| would) like to (?:schedule|set up|arrange|invite you to) "
    r"(?:an |a )?(?:phone screen|interview)\b",
    r"\b(?:schedule|book|invite|invitation|confirm)(?:\w+)?\b.{0,40}\bphone screen\b",
    r"\bphone screen\b.{0,40}\b(?:schedule|invite|invitation|with|for the)\b",
    r"\bnext round of interviews?\b",
    r"\b(?:complete|initiate|start|your) (?:a |the |your )?background check\b",
    r"\binterview reminders?\b",
    r"\breminders?\b.{0,24}\byour interviews?\b",
    r"\bupcoming interviews?\b",
)

_APPLIED_STRONG = (
    r"\bthank you for applying\b",
    r"\bthanks for applying\b",
    r"\bthank you for your application\b",
    r"\bthanks for your application\b",
    r"\bwe(?:'ve| have)? received your (?:application|resume|cv)\b",
    r"\byour application (?:has been|was|is) (?:successfully )?"
    r"(?:received|submitted|sent|under review|being reviewed)\b",
    r"\bapplication (?:has been|was) (?:successfully )?(?:received|submitted|sent)\b",
    r"\byour application was sent\b",
    r"\bapplication (?:received|submitted|confirmation)\b",
    r"\bconfirm(?:ing|ation of) (?:your |the )?application\b",
    r"\b(?:status of|update on|regarding) your application\b",
    r"\bapplication status\b",
    r"\bviewed your application\b",
    r"\bfollowing up on your application\b",
    r"\b(?:status of|update on|regarding) your candidacy\b",
    r"\byour candidacy (?:for|at|with)\b",
)

# Real when the message is about the recipient, not a job digest.
_APPLIED_WEAK = (
    r"\byou applied to\b",
    r"\bthank you for your interest in\b.{0,80}\b(?:role|position|team|opportunity)\b",
    r"\b(?:complete|finish) your application\b",
    r"\bapplication (?:is )?incomplete\b",
)

_KEYWORD_PATTERNS = (
    r"\bapplications?\b",
    r"\bapplied\b",
    r"\bapplying\b",
    r"\binterviews?\b",
    r"\bassessments?\b",
    r"\bcandidates?\b",
    r"\bcandidacy\b",
    r"\bresume\b",
    r"\bcv\b",
    r"\bphone screen\b",
    r"\byour application\b",
    r"\bnext steps\b",
    r"\boffer letter\b",
    r"\bjob offer\b",
    r"\boffer of employment\b",
)

_JOB_CONTEXT = re.compile(
    r"\b(applications?|applied|applying|candidac(?:y|ies)|candidates?|"
    r"interviews?|roles?|positions?|resumes?|cv|hiring|recruiter|employment|job)\b"
)

_DIGEST_RE = tuple(re.compile(p) for p in _DIGEST_PATTERNS)
_FOOTER_RE = tuple(re.compile(p) for p in _FOOTER_PATTERNS)
_NEXT_STEPS_RE = re.compile(r"\bnext steps\b")
_SECURITY_RE = tuple(re.compile(p) for p in _SECURITY_PATTERNS)
_BILLING_RE = tuple(re.compile(p) for p in _BILLING_PATTERNS)
_MEETING_INVITE_RE = tuple(re.compile(p) for p in _MEETING_INVITE_PATTERNS)
# A career footer is common in a real interview note. These tokens are the
# meeting itself, not "you are invited" or "please join" on a job ad.
# "Teams" and "Microsoft Teams" both count.
_STRONG_MEETING_RE = re.compile(
    r"\b(?:webex|zoom|google meet|(?:microsoft )?teams)\b"
    r"|\bmeeting (?:id|link|password|invite)\b"
)
_MEETING_LINK_RE = re.compile(
    r"\b(?:webex|zoom|google meet|(?:microsoft )?teams) link\b"
    r"|\bmeeting (?:id|link|password|invite)\b"
)
_GROUP_EVENT_RE = re.compile(
    r"\b(?:webinars?|info(?:rmation)? sessions?|career fairs?)\b"
)
_PERSONAL_INTERVIEW_RE = re.compile(r"\binterview\b(?!\s+(?:process|tips)\b)")
_SCHEDULE_CUE_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)\b"
    r"|\bavailability\b"
    r"|\btomorrow\b"
)
_REJECT_ALWAYS_RE = tuple(re.compile(p) for p in _REJECT_ALWAYS)
_REJECT_CONTEXT_RE = tuple(re.compile(p) for p in _REJECT_WITH_CONTEXT)
_OFFER_RE = tuple(re.compile(p) for p in _OFFER)
_ASSESSMENT_RE = tuple(re.compile(p) for p in _ASSESSMENT)
_INTERVIEW_RE = tuple(re.compile(p) for p in _INTERVIEW)
_APPLIED_STRONG_RE = tuple(re.compile(p) for p in _APPLIED_STRONG)
_APPLIED_WEAK_RE = tuple(re.compile(p) for p in _APPLIED_WEAK)
# Receipt or submit wording. Status, survey, and thank-you notes can still
# classify as applied, but they do not start a new cycle after a rejection.
_STRONG_CONFIRMATION = (
    r"\bwe(?:'ve| have)? received your (?:application|resume|cv)\b",
    r"\byour application (?:has been|was|is) (?:successfully )?"
    r"(?:received|submitted|sent)\b",
    r"\bapplication (?:has been|was) (?:successfully )?(?:received|submitted|sent)\b",
    r"\byour application was sent\b",
    r"\bapplication (?:received|submitted|confirmation)\b",
    r"\bconfirm(?:ing|ation of) (?:your |the )?application\b",
)
_STRONG_CONFIRMATION_RE = tuple(re.compile(p) for p in _STRONG_CONFIRMATION)
_KEYWORD_RE = tuple(re.compile(p) for p in _KEYWORD_PATTERNS)
_ATS_INTERVIEW_RE = re.compile(
    r"\b(?:interviews?|webex|zoom|google meet|(?:microsoft )?teams)\b"
)


@dataclass(frozen=True)
class SignalJudgment:
    """``application`` forces a lifecycle email. ``maybe`` goes to the LLM.
    ``skip`` is a newsletter, alert, or message with nothing to classify."""

    disposition: str
    stage: str | None = None


def combined_text(subject: str | None, body: str | None) -> str:
    raw = f"{subject or ''} {body or ''}"
    raw = (
        raw.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("`", "'")
    )
    return re.sub(r"\s+", " ", raw).strip().lower()


def _sender_domain(sender: str | None) -> str | None:
    match = re.search(r"@([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", sender or "")
    return match.group(1).lower() if match else None


def _domain_in(sender: str | None, domains: tuple[str, ...]) -> bool:
    domain = _sender_domain(sender)
    if not domain:
        return False
    return any(domain == known or domain.endswith("." + known) for known in domains)


def is_job_board_sender(sender: str | None) -> bool:
    return _domain_in(sender, JOB_BOARD_DOMAINS)


def is_alert_board_sender(sender: str | None) -> bool:
    return _domain_in(sender, ALERT_BOARD_DOMAINS)


def is_ats_sender(sender: str | None) -> bool:
    return _domain_in(sender, ATS_DOMAINS)


def _matches(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def is_digest_or_newsletter(text: str) -> bool:
    return _matches(_DIGEST_RE, text)


def is_career_footer(text: str) -> bool:
    """True for "apply now" or "open position" wording."""
    return _matches(_FOOTER_RE, text)


def _weak_stage_blocked(text: str) -> bool:
    """A digest or a career footer vetoes a weak stage.

    That is a weak applied line or a soft rejection. A direct confirmation,
    rejection, or interview still counts.
    """
    return is_digest_or_newsletter(text) or is_career_footer(text)


def _meeting_interview_blocked(text: str) -> bool:
    """A digest vetoes a meeting-invite interview. A career footer does too,
    unless the note names Zoom, Webex, Teams, Microsoft Teams, Google Meet,
    or a meeting id.
    """
    if is_digest_or_newsletter(text):
        return True
    return is_career_footer(text) and _STRONG_MEETING_RE.search(text) is None


def _ats_may_override_footer(text: str) -> bool:
    """An ATS footer note stays an interview with a meeting tool and a cue.

    A clock time is one cue. A personal interview, or a Zoom/Webex/Teams
    link, is another. "Zoom interviews available" on a posting is not.
    """
    if _GROUP_EVENT_RE.search(text) is not None:
        return False
    if re.search(r"\binterview\s+(?:process|tips)\b", text) is not None:
        return False
    if _STRONG_MEETING_RE.search(text) is None:
        return False
    return (
        _SCHEDULE_CUE_RE.search(text) is not None
        or _PERSONAL_INTERVIEW_RE.search(text) is not None
        or _MEETING_LINK_RE.search(text) is not None
    )


def _footer_ad_without_next_steps(text: str) -> bool:
    """A job ad whose only ad language is a career footer.

    The caller has already required that no lifecycle stage matched. "Send
    your resume" does not keep the message. A next-steps line does.
    """
    if not is_career_footer(text):
        return False
    return _NEXT_STEPS_RE.search(text) is None


def is_account_security(text: str) -> bool:
    return _matches(_SECURITY_RE, text)


def is_billing_statement(text: str) -> bool:
    return _matches(_BILLING_RE, text)


def meeting_invite_for_interview(text: str) -> bool:
    """A meeting invite that names an interview, not a newsletter mention.

    A webinar, info session, or career fair is not that invite. "Interview
    process" and "interview tips" are not a personal interview.
    """
    if _GROUP_EVENT_RE.search(text) is not None:
        return False
    if _PERSONAL_INTERVIEW_RE.search(text) is None:
        return False
    return _matches(_MEETING_INVITE_RE, text)


def ats_interview_correspondence(sender: str | None, text: str) -> bool:
    """An ATS interview invite or reminder that the lifecycle patterns missed."""
    if not is_ats_sender(sender):
        return False
    return _ATS_INTERVIEW_RE.search(text) is not None


def infer_stage_from_text(text: str) -> str | None:
    """Return a lifecycle stage when the wording is explicit, else None."""
    blocked = _weak_stage_blocked(text)
    if _matches(_REJECT_ALWAYS_RE, text):
        return "rejected"
    if (
        not blocked
        and _JOB_CONTEXT.search(text) is not None
        and _matches(_REJECT_CONTEXT_RE, text)
    ):
        return "rejected"
    if _matches(_OFFER_RE, text):
        return "offer"
    if _matches(_ASSESSMENT_RE, text):
        return "assessment"
    if _matches(_INTERVIEW_RE, text):
        return "interview"
    if not _meeting_interview_blocked(text) and meeting_invite_for_interview(text):
        return "interview"
    if _matches(_APPLIED_STRONG_RE, text):
        return "applied"
    if _matches(_APPLIED_WEAK_RE, text) and not blocked:
        return "applied"
    return None


def infer_stage(subject: str | None, body: str | None) -> str | None:
    return infer_stage_from_text(combined_text(subject, body))


def _keyword_hits(text: str) -> int:
    return sum(1 for pattern in _KEYWORD_RE if pattern.search(text))


def is_non_job_noise(sender: str | None, subject: str | None, body: str | None) -> bool:
    """True for obvious non-job mail.

    Marketing, newsletters, account or security notices, billing statements,
    and job-alert digests. A career footer with no next-steps line is a job
    ad. An explicit lifecycle email, a next-steps note, an ATS interview
    invite or reminder, and a meeting invite tied to an interview are not
    noise. Ambiguous mail is not noise: the caller leaves it for review.
    """
    text = combined_text(subject, body)
    if infer_stage_from_text(text):
        return False
    if is_account_security(text) or is_billing_statement(text):
        return True
    if is_digest_or_newsletter(text):
        return True
    if ats_interview_correspondence(sender, text) and (
        not _footer_ad_without_next_steps(text) or _ats_may_override_footer(text)
    ):
        return False
    if _footer_ad_without_next_steps(text):
        return True
    if is_alert_board_sender(sender):
        return True
    return False


def judge_email(sender: str | None, subject: str | None, body: str | None) -> SignalJudgment:
    text = combined_text(subject, body)
    stage = infer_stage_from_text(text)
    if stage:
        return SignalJudgment("application", stage)
    if is_account_security(text) or is_billing_statement(text):
        return SignalJudgment("skip")
    if is_digest_or_newsletter(text):
        return SignalJudgment("skip")
    if ats_interview_correspondence(sender, text) and (
        not _footer_ad_without_next_steps(text) or _ats_may_override_footer(text)
    ):
        return SignalJudgment("application", "interview")
    if _footer_ad_without_next_steps(text):
        return SignalJudgment("skip")
    if is_job_board_sender(sender):
        # Alerts from Indeed/LinkedIn/ATS domains need explicit lifecycle wording.
        logger.debug("job board email from %s without application wording", _sender_domain(sender))
        return SignalJudgment("skip")
    # One weak keyword (resume, application, interview) is not a clear
    # application and not an alert. Ask the model instead of skipping it.
    if _keyword_hits(text) >= 1:
        return SignalJudgment("maybe")
    # A leftover offer goes to the model only with a job word. Bare
    # "offer" in a bank or store promo stays skipped.
    if re.search(r"\boffers?\b", text) and _JOB_CONTEXT.search(text) is not None:
        return SignalJudgment("maybe")
    if re.search(r"\b(?:interview|assessment|phone screen)\b", text) and re.search(
        r"\b(?:schedule|invitation|invite|confirm|zoom|meet)\b", text
    ):
        return SignalJudgment("maybe")
    return SignalJudgment("skip")


def should_classify(sender: str | None, subject: str | None, body: str | None) -> bool:
    """True when the email is worth an LLM call (or already unambiguous)."""
    return judge_email(sender, subject, body).disposition != "skip"


def stage_rank(stage: str | None) -> int:
    if not stage:
        return 0
    return _STAGE_RANK.get(stage, 1)


def is_strong_confirmation(subject: str | None, body: str | None) -> bool:
    """True when the email is a receipt or submit confirmation, not a status note."""
    return _matches(_STRONG_CONFIRMATION_RE, combined_text(subject, body))


def reopens_rejected(
    stage: str | None,
    subject: str | None = None,
    body: str | None = None,
) -> bool:
    """True when a later strong confirmation starts a new cycle after a rejection.

    Real titles stay unique, so a second application to the same role reuses
    the rejected row. Stage rank would otherwise keep that row rejected.
    Interview, assessment, offer, and weak or status wording stay rejected.
    """
    chosen = canonicalize_stage(stage) or (stage or "")
    return str(chosen).lower() == "applied" and is_strong_confirmation(subject, body)


def merge_stages(model_stage: str | None, text_stage: str | None) -> str | None:
    """Prefer the email's stage when it is further along, and always keep a rejection."""
    model = canonicalize_stage(model_stage)
    text = text_stage if text_stage in _LIFECYCLE_STAGES else None
    if text == "rejected" or model == "rejected":
        return "rejected"
    if text and model and text in _STAGE_RANK and model in _STAGE_RANK:
        return text if _STAGE_RANK[text] >= _STAGE_RANK[model] else model
    return text or model


def reconcile_classification(
    sender: str | None,
    subject: str | None,
    body: str | None,
    result: EmailClassification | None,
) -> EmailClassification | None:
    """Correct unambiguous false negatives and newsletter false positives."""
    judgment = judge_email(sender, subject, body)
    if result is None:
        if judgment.disposition != "application":
            return None
        return EmailClassification(
            is_application=True,
            stage=judgment.stage,
            confidence="medium",
        )

    company = clean_optional_text(result.company)
    position = clean_optional_text(result.position)
    model_stage = canonicalize_stage(result.stage)
    stage = merge_stages(model_stage, judgment.stage)

    if judgment.disposition == "application":
        confidence = result.confidence if result.is_application else "medium"
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"
        return EmailClassification(
            is_application=True,
            company=company,
            position=position,
            stage=stage or judgment.stage,
            confidence=confidence,
        )

    if judgment.disposition == "skip" and result.is_application:
        # High enough that the row is Not relevant, not Needs review.
        return EmailClassification(
            is_application=False,
            company=company,
            position=position,
            stage=None,
            confidence="medium",
        )

    if (
        not result.is_application
        and model_stage in _LIFECYCLE_STAGES
        and judgment.disposition == "maybe"
    ):
        # The model named a real stage and then said it was not an application.
        return EmailClassification(
            is_application=True,
            company=company,
            position=position,
            stage=model_stage,
            confidence="medium",
        )

    return EmailClassification(
        is_application=bool(result.is_application),
        company=company,
        position=position,
        stage=stage if result.is_application else model_stage,
        confidence=result.confidence or "low",
    )
