from rest_framework.routers import DefaultRouter

from .api import ProjectViewSet, TaskPoolPolicyViewSet, TaskViewSet
from .ppm_api import ConsolidatedViewSet, PortfolioViewSet, ProgramViewSet

router = DefaultRouter()
router.register("programas-projetos", ProgramViewSet, basename="management-program")
router.register("portfolios-gestao", PortfolioViewSet, basename="management-portfolio")
router.register("gestao-consolidada", ConsolidatedViewSet, basename="consolidated-management")
router.register("projetos", ProjectViewSet, basename="project")
router.register("tarefas", TaskViewSet, basename="task")
router.register("politicas-pool", TaskPoolPolicyViewSet, basename="task-pool-policy")

urlpatterns = router.urls
