"""Background token refresh scheduler.

Proactively refreshes QBO tokens before they expire so API clients
never encounter expired tokens.

QBO access tokens expire after 1 hour. We refresh every 45 minutes
to maintain a 15-minute buffer.
"""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.qbo_company import QboCompany
from app.services.qbo_service import QBOService
from app.utils.clock import as_utc, utcnow

logger = logging.getLogger(__name__)

# Refresh tokens that expire within this time
REFRESH_THRESHOLD = timedelta(minutes=20)


async def _reload(db: Session, company: QboCompany) -> None:
    """Re-read `company` just before its refresh.

    The connection is checked out in a thread, so a pool wait never blocks
    the event loop. The read itself runs on the loop: from it to the
    refresh's commit nothing awaits, so a request refreshing the same company
    (also on the loop) cannot slip in between the read and the spend of the
    refresh token. Intuit rotates that token on every refresh.
    """
    await asyncio.to_thread(db.connection)
    db.refresh(company)

# How often to check for tokens needing refresh
CHECK_INTERVAL_SECONDS = 45 * 60  # 45 minutes


class TokenRefreshScheduler:
    """Background scheduler for proactive token refresh."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._running = False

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
        # Connections are checked out in a worker thread before each use, so a
        # pool wait (up to 30s when a burst holds every connection) never runs
        # on the event loop. No expiry on commit, so reading a company after a
        # refresh commits does not reload it there either (outage 2026-12-10).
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
            await asyncio.to_thread(db.connection)
            candidates = db.query(QboCompany).filter(
                QboCompany.token_status == "active",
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
                    await _reload(db, company)
                    if (
                        company.token_status != "active"
                        or company.refresh_token is None
                        or company.token_expires_at is None
                        or as_utc(company.token_expires_at) > threshold
                    ):
                        continue
                    qbo_service._refresh_token(company)
                    logger.info(f"Proactively refreshed token for {company.code}")
                except Exception as e:
                    logger.error(f"Failed to refresh token for {company.code}: {e}")

        finally:
            db.close()

    async def refresh_all_now(self) -> dict:
        """Manually refresh all active tokens immediately.

        Returns:
            Dict with refresh results
        """
        db = SessionLocal(expire_on_commit=False)  # see _refresh_expiring_tokens
        results = {"refreshed": [], "failed": [], "skipped": []}

        try:
            await asyncio.to_thread(db.connection)
            companies = db.query(QboCompany).filter(
                QboCompany.token_status.in_(["active", "refresh_failed"]),
                QboCompany.refresh_token.isnot(None),
            ).all()

            qbo_service = QBOService(db)
            for company in companies:
                try:
                    await _reload(db, company)  # see _refresh_expiring_tokens
                    if (
                        company.token_status not in ("active", "refresh_failed")
                        or company.refresh_token is None
                    ):
                        continue
                    qbo_service._refresh_token(company)
                    results["refreshed"].append(company.code)
                    logger.info(f"Manually refreshed token for {company.code}")
                except Exception as e:
                    results["failed"].append({"code": company.code, "error": str(e)})
                    logger.error(f"Failed to refresh token for {company.code}: {e}")

            # Find disconnected companies
            await asyncio.to_thread(db.connection)
            disconnected = db.query(QboCompany).filter(
                QboCompany.token_status == "disconnected"
            ).all()
            results["skipped"] = [c.code for c in disconnected]

        finally:
            db.close()

        return results


# Global scheduler instance
token_scheduler = TokenRefreshScheduler()
