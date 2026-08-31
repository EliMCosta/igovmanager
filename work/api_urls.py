from rest_framework.routers import DefaultRouter

from .api import ProjectViewSet, TaskPoolPolicyViewSet, TaskViewSet

router = DefaultRouter()
router.register("projetos", ProjectViewSet, basename="project")
router.register("tarefas", TaskViewSet, basename="task")
router.register("politicas-pool", TaskPoolPolicyViewSet, basename="task-pool-policy")

urlpatterns = router.urls
