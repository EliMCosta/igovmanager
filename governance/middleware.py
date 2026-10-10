"""Request handling owned by governance features."""

from governance.services.grc_journey import bind_journey, journey_url


class GRCJourneyMiddleware:
    """Binds the explicit risk-planning journey on planning pages and keeps it on their redirects."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code in {301, 302, 303, 307, 308} and response.has_header("Location"):
            response["Location"] = journey_url(request, response["Location"])
        return response

    def process_view(self, request, view_func, view_args, view_kwargs):
        bind_journey(request)
