from django import template

from work.permissions import can_configure_project

register = template.Library()


@register.simple_tag
def project_can_configure(project, user):
    return can_configure_project(user, project)
