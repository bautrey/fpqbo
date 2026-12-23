"""Background token refresh scheduler.

Proactively refreshes QBO tokens before they expire so API clients
never encounter expired tokens.

QBO access tokens expire after 1 hour. We refresh every 45 minutes
to maintain a 15-minute buffer.
"""

import asyncio
import logging
from datetime import timedelta

from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.database import SessionLocal
from app.models.qbo_company import QboCompany
from app.services.qbo_service import QBOService
from app.utils.clock import as_utc, utcnow

logger = logging.getLogger(__name__)

# Refresh tokens that expire within this time
REFRESH_THRESHOLD = timedelta(minutes=20)

# Every connection nobody has deliberately disconnected. A refused token is tried
# again each cycle, which heals a wrong refusal and repeats the log line that
# alerts match on (`_refresh_token`) while a reconnect is still needed.
REFRESHABLE_STATUSES = ("active", "refresh_failed", "expired")

# How often to check for tokens needing refresh
CHECK_INTERVAL_SECONDS = 45 * 60  # 45 minutes


class TokenRefreshScheduler:
    """Background scheduler for proactive token refresh."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._running = False
        self._job: asyncio.Future | None = None

    async def start(self):
        """Start the background refresh task."""
        if self._running:
            logger.warning("Token refresh scheduler already running")
            return

        self._running = True
        self._task = asyncio.create_task(self._refresh_loop())
        logger.info("Token refresh scheduler started")

    async def stop(self):
        """Stop the background refresh task."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._job:
            # Cancelling the task leaves the job's thread running. Intuit may have
            # rotated a token already, so exiting before its commit would lose it.
            await asyncio.wait({self._job})
        logger.info("Token refresh scheduler stopped")

    async def _refresh_loop(self):
        """Main loop that periodically refreshes tokens."""
        # Initial delay to let the app start up
        await asyncio.sleep(30)

        while self._running:
            try:
                await self._refresh_expiring_tokens()
            except Exception as e:
                logger.error(f"Error in token refresh loop: {e}")

            # Wait for next check interval
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)

    async def _refresh_expiring_tokens(self):
        """Refresh all tokens that are expiring soon."""
        # The whole job runs in one worker thread, so neither a pool wait nor
        # Intuit blocks the event loop (outage 2026-12-10), and a shutdown that
        # cancels this await cannot strand a connection: the thread closes its
        # own session. `stop` waits for the shielded job.
        self._job = asyncio.ensure_future(run_in_threadpool(self._refresh_expiring))
        await asyncio.shield(self._job)

    def _refresh_expiring(self):
        # No expiry on commit: reading a company after its refresh commits would
        # check out another connection.
        db = SessionLocal(expire_on_commit=False)
        try:
            # The expiry comparison happens in Python, not in SQL.
            #
            # This is the one comparison in the service that Postgres resolves
            # rather than Python, and the two behave differently on a
            # mismatch: Python raises TypeError on naive-vs-aware, Postgres
            # silently coerces using the session TimeZone and returns a
            # different set of rows. `init_db()` only calls create_all and
            # never applies Alembic, so this query can run against either
            # `timestamp` or `timestamptz` depending on whether the migration
            # has been applied to that database — and picking the wrong
            # companies here means a token quietly lapses.
            #
            # as_utc gives one comparison that is correct for both column
            # types and independent of any server setting. The candidate set
            # is the connected companies, which is a handful.
            threshold = utcnow() + REFRESH_THRESHOLD
            candidates = db.query(QboCompany).filter(
                QboCompany.token_status.in_(REFRESHABLE_STATUSES),
                QboCompany.refresh_token.isnot(None),
            ).all()
            # NULL expiry stays excluded, matching what the SQL `<=` did.
            companies = [
                c
                for c in candidates
                if c.token_expires_at is not None
                and as_utc(c.token_expires_at) <= threshold
            ]

            if not companies:
                logger.debug("No tokens need refresh")
                return

            logger.info(f"Found {len(companies)} tokens to refresh proactively")

            # Refresh each company's token
            qbo_service = QBOService(db)
            for company in companies:
                try:
                    # While this job waited, a request may have refreshed the
                    # company or an admin disconnected it: decide on the row
                    # as it is now.
                    if qbo_service.refresh_if(
                        company,
                        lambda c: c.token_status in REFRESHABLE_STATUSES
                        and c.refresh_token is not None
                        and c.token_expires_at is not None
                        and as_utc(c.token_expires_at) <= threshold,
                    ):
                        logger.info(f"Proactively refreshed token for {company.code}")
                except Exception as e:
                    logger.error(f"Failed to refresh token for {company.code}: {e}")

        finally:
            db.close()

    async def refresh_all_now(self) -> dict:
        """Manually refresh every connected company's token immediately.

        Returns:
            Dict with refresh results
        """
        return await run_in_threadpool(self._refresh_all)  # see _refresh_expiring_tokens

    def _refresh_all(self) -> dict:
        db = SessionLocal(expire_on_commit=False)
        results = {"refreshed": [], "failed": [], "skipped": []}

        try:
            companies = db.query(QboCompany).filter(
                QboCompany.token_status.in_(REFRESHABLE_STATUSES),
                QboCompany.refresh_token.isnot(None),
            ).all()

            qbo_service = QBOService(db)
            for company in companies:
                try:
                    if qbo_service.refresh_if(
                        company,
                        lambda c: c.token_status in REFRESHABLE_STATUSES
                        and c.refresh_token is not None,
                    ):
                        results["refreshed"].append(company.code)
                        logger.info(f"Manually refreshed token for {company.code}")
                except Exception as e:
                    results["failed"].append({"code": company.code, "error": str(e)})
                    logger.error(f"Failed to refresh token for {company.code}: {e}")

            # Find disconnected companies
            disconnected = db.query(QboCompany).filter(
                QboCompany.token_status == "disconnected"
            ).all()
            results["skipped"] = [c.code for c in disconnected]

        finally:
            db.close()

        return results


# Global scheduler instance
token_scheduler = TokenRefreshScheduler()
