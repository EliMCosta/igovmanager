from rest_framework.routers import DefaultRouter

from .api import ProjectViewSet, TaskPoolPolicyViewSet, TaskViewSet
from .ppm_api import ConsolidatedViewSet, PortfolioViewSet, ProgramViewSet

router = DefaultRouter()
router.register("project-programs", ProgramViewSet, basename="management-program")
router.register("management-portfolios", PortfolioViewSet, basename="management-portfolio")
router.register("consolidated-management", ConsolidatedViewSet, basename="consolidated-management")
router.register("projects", ProjectViewSet, basename="project")
router.register("tasks", TaskViewSet, basename="task")
router.register("pool-policies", TaskPoolPolicyViewSet, basename="task-pool-policy")

urlpatterns = router.urls
