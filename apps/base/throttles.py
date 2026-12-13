from rest_framework.throttling import UserRateThrottle


class WorkerRateThrottle(UserRateThrottle):
    """
    Per-user (or, without a login, per-IP) limit for the endpoints that
    evaluation workers and the worker autoscaling Lambdas call.

    Their callers are machines that poll, so they make more calls a minute
    than a person does: the FALCON worker peaked at 66 a minute in December
    2026. A separate scope keeps them from using up, or being cut off by,
    the general per-user limit, while still stopping a runaway loop.
    """

    scope = "worker"
