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
        state = store.record_outage_state()
        if error is not None:
            if state is None:
                state = {"failed_at": at.isoformat()}
                store.keep_record_outage(state)
                log.warning("approvals record read first failed at %s (%s)", store.iso(at), error)
            started = store.parse(state["failed_at"])
            if self.channel and not state.get("outage_attempted") and at - started >= OUTAGE_AFTER:
                # Keep the attempt before posting so a restart cannot repeat an uncertain send.
                store.keep_record_outage({**state, "outage_attempted": True})
                self.post("outage", f"The approvals hub cannot read Pod Base. The first failed read was at "
                                    f"{store.iso(started)}.")
        elif state is not None:
            started = store.iso(store.parse(state["failed_at"]))
            resumed = store.iso(at)
            log.info("approvals record reads resumed at %s after first failing at %s", resumed, started)
            store.keep_record_outage(None)
            if self.channel and state.get("outage_attempted"):
                self.post("recovery", f"The approvals hub can read Pod Base again. Reads first failed at {started} "
                                      f"and resumed at {resumed}.")

    def post(self, kind, text):
        log.info("posting approvals record %s notice at %s", kind, store.iso())
        try:
            ts = slackapi.post_outage_notice(self.channel, text)
        except Exception:
            log.exception("approvals record %s notice failed at %s", kind, store.iso())
        else:
            log.info("approvals record %s notice confirmed at %s (Slack ts %s)", kind, store.iso(), ts)
