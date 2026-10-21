from core.api import Router

from .api import (
    ProjectTemplateViewSet,
    ProjectViewSet,
    TaskPoolPolicyViewSet,
    TaskTemplateViewSet,
    TaskViewSet,
)
from .ppm_api import ConsolidatedViewSet, PortfolioViewSet, ProgramViewSet
from .read_api import FlowRunViewSet, TaskAssigneeViewSet
from .routine_api import RoutineViewSet

router = Router()
router.include_root_view = False
router.register("portfolio/portfolio-management/program", ProgramViewSet, basename="management-program")
router.register("portfolio/portfolio-management/portfolio", PortfolioViewSet, basename="management-portfolio")
router.register("portfolio/portfolio-management", ConsolidatedViewSet, basename="consolidated-management")
router.register("portfolio/projects/templates", ProjectTemplateViewSet, basename="project-template")
router.register("portfolio/projects", ProjectViewSet, basename="project")
router.register("tasks/pool-policies", TaskPoolPolicyViewSet, basename="task-pool-policy")
router.register("tasks/routines", RoutineViewSet, basename="routine")
router.register("tasks/templates", TaskTemplateViewSet, basename="task-template")
router.register("tasks/flows", FlowRunViewSet, basename="flow-run")
router.register("tasks/assignees", TaskAssigneeViewSet, basename="task-assignee")
router.register("tasks", TaskViewSet, basename="task")

urlpatterns = router.urls
