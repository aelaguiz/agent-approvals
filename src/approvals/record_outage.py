"""The hub's Slack notices for a gap in its reads of the approval record."""

import logging
import queue
from datetime import timedelta

from . import slackapi, store


log = logging.getLogger("approvals")
OUTAGE_AFTER = timedelta(seconds=180)


class RecordOutage:
    def __init__(self, channel):
        self.channel = channel
        self.observations = queue.Queue()

    def observe(self, error=None):
        # The carrier must be free to carry answers as soon as reads resume.
        self.observations.put((store.now(), type(error).__name__ if error is not None else None))

    def process_observation(self):
        try:
            at, error = self.observations.get(timeout=1)
        except queue.Empty:
            return
        try:
            state = store.record_outage_state()
            if state is not None:
                started = store.parse(state["failed_at"])
                last = store.parse(state.get("last_failed_at", state["failed_at"]))
                if started.tzinfo is None or last.tzinfo is None or last < started:
                    raise ValueError("invalid failure interval")
        except (KeyError, ValueError, TypeError):
            log.warning("invalid approvals outage state, restarting observation")
            store.keep_record_outage(None)
            state = None
        if error is not None:
            # A long gap with no reads proves neither continuous failure nor a recovery.
            if state is not None and at - last > OUTAGE_AFTER:
                log.warning("approvals record unobserved after %s until %s; recovery time unknown",
                            store.iso(last), store.iso(at))
                state = None
            if state is None:
                started = at
                state = {"failed_at": started.isoformat()}
                log.warning("approvals record read first failed at %s (%s)", store.iso(at), error)
            state["last_failed_at"] = at.isoformat()
            if state.get("outage_attempted"):
                store.keep_record_outage(state)
                return
            if self.channel and at - started >= OUTAGE_AFTER:
                # Keep the attempt before posting so a restart cannot repeat an uncertain send.
                state["outage_attempted"] = True
                store.keep_record_outage(state)
                if self.post("outage", f"The approvals hub cannot read Pod Base. The first failed read was at "
                                       f"{store.iso(started)}."):
                    store.keep_record_outage({**state, "confirmed": True})
            else:
                store.keep_record_outage(state)
        elif state is not None:
            started = store.iso(started)
            resumed = store.iso(at)
            log.info("approvals record reads resumed at %s after first failing at %s", resumed, started)
            store.keep_record_outage(None)
            if self.channel and state.get("outage_attempted"):
                note = "" if state.get("confirmed") else " Delivery of the outage notice was unconfirmed."
                self.post("recovery", f"The approvals hub can read Pod Base again. Reads first failed at {started} "
                                      f"and resumed at {resumed}.{note}")

    def post(self, kind, text):
        log.info("posting approvals record %s notice at %s", kind, store.iso())
        try:
            ts = slackapi.post_outage_notice(self.channel, text)
        except Exception:
            log.exception("approvals record %s notice failed at %s", kind, store.iso())
        else:
            log.info("approvals record %s notice confirmed at %s (Slack ts %s)", kind, store.iso(), ts)
            return True
