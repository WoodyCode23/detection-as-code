"""ci: ask the nightops controller to re-run the detection test suite.

The watcher launches nothing. It writes nightops-out/ci-request.json (nightops.api.request_run_ci); the controller runs the
one allowlisted command (`gh workflow run detections.yml --ref main`, nightops/procs.py) and allows one run per hour.
No event data goes into the request. Requests are also coalesced here: a second one within the hour is not written."""

from __future__ import annotations

from nightops import api

from ..events import Event
from . import Env

MIN_INTERVAL_S = 3600


def run(events: list[Event], env: Env) -> dict:
    last = env.state.meta.get("ci_last_request")
    now = env.now.timestamp()
    if isinstance(last, (int, float)) and 0 <= now - last < MIN_INTERVAL_S:
        return {"outcome": "coalesced", "detail": "a CI request was written within the last hour"}
    api.request_run_ci("watch", "watch", out=env.nightops_out, now=env.now)
    env.state.meta["ci_last_request"] = now
    return {"outcome": "requested"}
