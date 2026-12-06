"""API package for training-core HTTP routes.

Each module (projects/experiments/envpresets/datasets/jobs/pools) exports
plain Django view functions that the loader auto-registers via manifest
``api_routes``. The middleware fills in ``request.principal`` /
``request.jwt_payload`` from JWT; views convert that into an ``ActorContext``
before delegating to the service layer.
"""
