"""Drive owner transitions explicitly in tests, without polling or sleeps."""


def handoff(daemon):
    if daemon._finalizing:
        daemon._finalizing.stopped.result(timeout=3)
        daemon._reap_processing()


def complete(daemon):
    handoff(daemon)
    assert daemon._jobs
    outcome = daemon._jobs[-1][1].result(timeout=3)
    daemon._reap_processing()
    return outcome
