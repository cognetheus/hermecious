"""Imports every ORM module so `Base.metadata` is complete (Alembic env, drift test)."""


def register_models() -> None:
    import app.accounts.models  # noqa: F401
    import app.approvals.models  # noqa: F401
    import app.auth.models  # noqa: F401
    import app.autoreply.models  # noqa: F401
    import app.campaigns.models  # noqa: F401
    import app.contacts.models  # noqa: F401
    import app.conversations.models  # noqa: F401
    import app.discovery.models  # noqa: F401
    import app.drafts.models  # noqa: F401
    import app.evaluation.models  # noqa: F401
    import app.inbox.models  # noqa: F401
    import app.intent.models  # noqa: F401
    import app.jobs.models  # noqa: F401
    import app.offers.models  # noqa: F401
    import app.qualification.models  # noqa: F401
    import app.release.models  # noqa: F401
    import app.replies.models  # noqa: F401
    import app.research.models  # noqa: F401
    import app.resolution.models  # noqa: F401
    import app.signals.models  # noqa: F401
    import app.simulations.models  # noqa: F401
    import app.whatsapp.models  # noqa: F401
