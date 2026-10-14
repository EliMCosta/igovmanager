from core.api import Router

from .api import ProjectViewSet, TaskPoolPolicyViewSet, TaskViewSet
from .ppm_api import ConsolidatedViewSet, PortfolioViewSet, ProgramViewSet
from .routine_api import RoutineViewSet

router = Router()
router.include_root_view = False
router.register("portfolio/portfolio-management/program", ProgramViewSet, basename="management-program")
router.register("portfolio/portfolio-management/portfolio", PortfolioViewSet, basename="management-portfolio")
router.register("portfolio/portfolio-management", ConsolidatedViewSet, basename="consolidated-management")
router.register("portfolio/projects", ProjectViewSet, basename="project")
router.register("tasks/pool-policies", TaskPoolPolicyViewSet, basename="task-pool-policy")
router.register("tasks/routines", RoutineViewSet, basename="routine")
router.register("tasks", TaskViewSet, basename="task")

urlpatterns = router.urls
