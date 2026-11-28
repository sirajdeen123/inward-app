from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "inward.core"
    label = "core"
    verbose_name = "Masters, audit and documents"

    def ready(self):
        from inward.accounts import approvals
        from inward.core import exceptions
        approvals.register(exceptions.RESOLVE, exceptions.apply_resolve)
