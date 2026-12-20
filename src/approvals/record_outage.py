"""The hub's Slack notices for a gap in its reads of the approval record."""

import logging
import queue
from datetime import timedelta

from . import sentry_alerts, slackapi, store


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
        alerted = state and state.get("outage_attempted")
        note = " Delivery of the outage notice was unconfirmed." if alerted and not state.get("confirmed") else ""
        if error is not None:
            # A long gap with no reads proves neither continuous failure nor a recovery.
            if state is not None and at - last > OUTAGE_AFTER:
                log.warning("approvals record unobserved after %s until %s; recovery time unknown",
                            store.iso(last), store.iso(at))
                if alerted:
                    log.warning("approvals record read first failed at %s (%s)", store.iso(at), error)
                    # Retire the old alert before sending, even if Slack's reply is lost.
                    store.keep_record_outage({"failed_at": at.isoformat(), "last_failed_at": at.isoformat()})
                    self.post("gap", f"Closing the alert for reads that first failed at {store.iso(started)}. "
                                     f"The approvals hub observed no Pod Base reads between {store.iso(last)} "
                                     f"and {store.iso(at)}. It cannot tell whether reads recovered in that gap. "
                                     f"The latest read failed.{note}")
                    return
                state = None
            if state is None:
                started = at
                state = {"failed_at": started.isoformat()}
                log.warning("approvals record read first failed at %s (%s)", store.iso(at), error)
            state["last_failed_at"] = at.isoformat()
            if state.get("outage_attempted"):
                store.keep_record_outage(state)
                return
            if (self.channel or sentry_alerts.enabled()) and at - started >= OUTAGE_AFTER:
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
            timing = "succeeded again by" if at - last > OUTAGE_AFTER else "resumed at"
            log.info("approvals record reads %s %s after first failing at %s", timing, resumed, started)
            store.keep_record_outage(None)
            if alerted:
                self.post("recovery", f"The approvals hub can read Pod Base again. Reads first failed at {started} "
                                      f"and {timing} {resumed}.{note}")

    def post(self, kind, text):
        log.info("posting approvals record %s notice at %s", kind, store.iso())
        if kind == "outage" and sentry_alerts.send("record_read_outage"):
            return True
        if not self.channel:
            return None
        try:
            ts = slackapi.post_outage_notice(self.channel, text)
        except Exception:
            log.exception("approvals record %s notice failed at %s", kind, store.iso())
        else:
            log.info("approvals record %s notice confirmed at %s (Slack ts %s)", kind, store.iso(), ts)
            return True
